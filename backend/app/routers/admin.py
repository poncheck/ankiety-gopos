import os
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from pydantic import BaseModel, Field
from sqlalchemy import delete as sa_delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models.db import AdminUser, Answer, AppSettings, Category, ProductCache, Question, SurveyResponse
from app.services.gopos import debug_bill, sync_categories, sync_items

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 8
UPLOAD_DIR = "/app/static/uploads"
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
_RATE_WINDOW = 60  # sekund
_RATE_MAX = 5     # prób na okno

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer_scheme = HTTPBearer()

_login_attempts: dict[str, list[float]] = defaultdict(list)


class InstructionsUpdate(BaseModel):
    text: str | None = None

router = APIRouter()


# ---------- Auth ----------

class LoginRequest(BaseModel):
    username: str
    password: str


def _create_token(username: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode({"sub": username, "exp": expire}, settings.secret_key, algorithm=ALGORITHM)


def _check_rate_limit(ip: str) -> None:
    now = time.time()
    _login_attempts[ip] = [t for t in _login_attempts[ip] if now - t < _RATE_WINDOW]
    if len(_login_attempts[ip]) >= _RATE_MAX:
        raise HTTPException(status_code=429, detail="Zbyt wiele prób logowania. Poczekaj minutę.")
    _login_attempts[ip].append(now)


async def _get_current_admin(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> str:
    try:
        payload = jwt.decode(credentials.credentials, settings.secret_key, algorithms=[ALGORITHM])
        username: str | None = payload.get("sub")
        if not username:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Nieautoryzowany")
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Nieważny token")

    result = await db.execute(select(AdminUser).where(AdminUser.username == username, AdminUser.is_active == True))  # noqa: E712
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Użytkownik nieaktywny lub usunięty")
    return username


@router.post("/login")
async def login(body: LoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(client_ip)

    result = await db.execute(select(AdminUser).where(AdminUser.username == body.username, AdminUser.is_active == True))  # noqa: E712
    user = result.scalar_one_or_none()
    if not user or not pwd_context.verify(body.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Błędne dane logowania")

    token = _create_token(user.username)
    return {"access_token": token, "token_type": "bearer"}


# ---------- User management ----------

class UserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=8)


class PasswordChange(BaseModel):
    new_password: str = Field(..., min_length=8)


@router.get("/users", dependencies=[Depends(_get_current_admin)])
async def list_users(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(AdminUser).order_by(AdminUser.created_at))
    users = result.scalars().all()
    return [{"id": u.id, "username": u.username, "is_active": u.is_active, "created_at": u.created_at} for u in users]


@router.post("/users", dependencies=[Depends(_get_current_admin)], status_code=201)
async def create_user(body: UserCreate, db: AsyncSession = Depends(get_db)):
    existing = await db.execute(select(AdminUser).where(AdminUser.username == body.username))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Użytkownik o tej nazwie już istnieje")
    user = AdminUser(username=body.username, password_hash=pwd_context.hash(body.password))
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return {"id": user.id, "username": user.username, "created_at": user.created_at}


@router.delete("/users/{user_id}")
async def delete_user(user_id: int, current_username: str = Depends(_get_current_admin), db: AsyncSession = Depends(get_db)):
    user = await db.get(AdminUser, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Użytkownik nie istnieje")
    if user.username == current_username:
        raise HTTPException(status_code=400, detail="Nie możesz usunąć własnego konta")
    await db.delete(user)
    await db.commit()
    return {"deleted": user_id}


@router.put("/users/{user_id}/password", dependencies=[Depends(_get_current_admin)])
async def change_password(user_id: int, body: PasswordChange, db: AsyncSession = Depends(get_db)):
    user = await db.get(AdminUser, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Użytkownik nie istnieje")
    user.password_hash = pwd_context.hash(body.new_password)
    await db.commit()
    return {"status": "ok"}


# ---------- Categories ----------

@router.get("/categories", dependencies=[Depends(_get_current_admin)])
async def list_categories(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(
            Category.id,
            Category.gopos_id,
            Category.name,
            Category.excluded_from_survey,
            Category.created_at,
            func.count(Question.id).label("question_count"),
        )
        .outerjoin(Question, Question.category_id == Category.id)
        .group_by(Category.id)
        .order_by(Category.name)
    )
    rows = result.all()
    return [
        {
            "id": r.id,
            "gopos_id": r.gopos_id,
            "name": r.name,
            "excluded_from_survey": r.excluded_from_survey,
            "created_at": r.created_at,
            "question_count": r.question_count,
        }
        for r in rows
    ]


@router.post("/categories/sync", dependencies=[Depends(_get_current_admin)])
async def sync_categories_endpoint(db: AsyncSession = Depends(get_db)):
    added, updated = await sync_categories(db)
    return {"added": added, "updated": updated}


class CategoryExclusionUpdate(BaseModel):
    excluded_from_survey: bool


@router.put("/categories/{category_id}/exclusion", dependencies=[Depends(_get_current_admin)])
async def update_category_exclusion(category_id: int, body: CategoryExclusionUpdate, db: AsyncSession = Depends(get_db)):
    """Włącza/wyłącza wykluczenie kategorii z ankiety — produkty tej kategorii
    (np. opakowania na wynos) przestają być pokazywane klientowi do oceny."""
    cat = await db.get(Category, category_id)
    if not cat:
        raise HTTPException(status_code=404, detail="Kategoria nie istnieje")
    cat.excluded_from_survey = body.excluded_from_survey
    await db.commit()
    return {"id": cat.id, "excluded_from_survey": cat.excluded_from_survey}


# ---------- Questions ----------

@router.get("/categories/{category_id}/questions", dependencies=[Depends(_get_current_admin)])
async def list_questions(category_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Question)
        .where(Question.category_id == category_id)
        .order_by(Question.position, Question.id)
    )
    questions = result.scalars().all()
    return [
        {
            "id": q.id,
            "category_id": q.category_id,
            "text": q.text,
            "type": q.type,
            "options": q.options,
            "position": q.position,
            "active": q.active,
            "created_at": q.created_at,
        }
        for q in questions
    ]


class QuestionCreate(BaseModel):
    text: str
    type: str
    options: list[str] | None = None
    position: int = 0
    active: bool = True


@router.post("/categories/{category_id}/questions", dependencies=[Depends(_get_current_admin)])
async def create_question(category_id: int, body: QuestionCreate, db: AsyncSession = Depends(get_db)):
    cat = await db.get(Category, category_id)
    if not cat:
        raise HTTPException(status_code=404, detail="Kategoria nie istnieje")
    if body.type not in ("rating", "yesno", "text", "choice"):
        raise HTTPException(status_code=422, detail="Nieprawidłowy typ pytania")
    q = Question(
        category_id=category_id,
        text=body.text,
        type=body.type,
        options=body.options,
        position=body.position,
        active=body.active,
    )
    db.add(q)
    await db.commit()
    await db.refresh(q)
    return {"id": q.id, "category_id": q.category_id, "text": q.text, "type": q.type,
            "options": q.options, "position": q.position, "active": q.active}


class QuestionUpdate(BaseModel):
    text: str | None = None
    type: str | None = None
    options: list[str] | None = None
    position: int | None = None
    active: bool | None = None


@router.put("/questions/{question_id}", dependencies=[Depends(_get_current_admin)])
async def update_question(question_id: int, body: QuestionUpdate, db: AsyncSession = Depends(get_db)):
    q = await db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="Pytanie nie istnieje")
    if body.text is not None:
        q.text = body.text
    if body.type is not None:
        if body.type not in ("rating", "yesno", "text", "choice"):
            raise HTTPException(status_code=422, detail="Nieprawidłowy typ pytania")
        q.type = body.type
    if body.options is not None:
        q.options = body.options
    if body.position is not None:
        q.position = body.position
    if body.active is not None:
        q.active = body.active
    await db.commit()
    await db.refresh(q)
    return {"id": q.id, "text": q.text, "type": q.type, "options": q.options,
            "position": q.position, "active": q.active}


@router.delete("/questions/{question_id}", dependencies=[Depends(_get_current_admin)])
async def delete_question(question_id: int, db: AsyncSession = Depends(get_db)):
    q = await db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="Pytanie nie istnieje")
    await db.delete(q)
    await db.commit()
    return {"deleted": question_id}


# ---------- Responses ----------

def _parse_date_boundary(value: str | None, end_of_day: bool = False) -> datetime | None:
    """Parsuje datę z query param (YYYY-MM-DD lub ISO datetime) na UTC datetime.
    Przy end_of_day=True ustawia 23:59:59, żeby date_to było inclusive."""
    if not value:
        return None
    try:
        if len(value) == 10:  # YYYY-MM-DD
            dt = datetime.strptime(value, "%Y-%m-%d")
            if end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
            return dt
        return datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(422, f"Nieprawidłowy format daty: '{value}' — użyj YYYY-MM-DD")


def _response_date_filters(date_from: str | None, date_to: str | None) -> list:
    filters = []
    df = _parse_date_boundary(date_from)
    dt = _parse_date_boundary(date_to, end_of_day=True)
    if df:
        filters.append(SurveyResponse.created_at >= df)
    if dt:
        filters.append(SurveyResponse.created_at <= dt)
    return filters


@router.get("/responses", dependencies=[Depends(_get_current_admin)])
async def list_responses(
    page: int = 0,
    size: int = 20,
    date_from: str | None = None,
    date_to: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    filters = _response_date_filters(date_from, date_to)

    total_result = await db.execute(select(func.count(SurveyResponse.id)).where(*filters))
    total = total_result.scalar()

    result = await db.execute(
        select(SurveyResponse)
        .where(*filters)
        .order_by(SurveyResponse.created_at.desc())
        .offset(page * size)
        .limit(size)
    )
    responses = result.scalars().all()

    items = []
    for r in responses:
        answers_result = await db.execute(
            select(func.count(Answer.id)).where(Answer.response_id == r.id)
        )
        answer_count = answers_result.scalar()

        # Distinct produkty w tej odpowiedzi (zachowaj kolejność wg product_id)
        products_result = await db.execute(
            select(Answer.product_id, Answer.product_name)
            .where(Answer.response_id == r.id)
            .group_by(Answer.product_id, Answer.product_name)
        )
        products = [
            {"id": row.product_id, "name": row.product_name or row.product_id}
            for row in products_result.all()
        ]

        items.append({
            "id": r.id,
            "fiscal_ref_id": r.fiscal_ref_id,
            "gopos_order_number": r.gopos_order_number,
            "created_at": r.created_at,
            "answer_count": answer_count,
            "products": products,
            "email": r.email,
            "code": r.code,
            "marketing_consent": r.marketing_consent,
        })

    return {"total": total, "page": page, "size": size, "items": items}


@router.get("/responses/{response_id}", dependencies=[Depends(_get_current_admin)])
async def get_response(response_id: int, db: AsyncSession = Depends(get_db)):
    r = await db.get(SurveyResponse, response_id)
    if not r:
        raise HTTPException(status_code=404, detail="Odpowiedź nie istnieje")

    answers_result = await db.execute(
        select(Answer).where(Answer.response_id == response_id).order_by(Answer.product_name, Answer.id)
    )
    answers = answers_result.scalars().all()

    return {
        "id": r.id,
        "fiscal_ref_id": r.fiscal_ref_id,
        "gopos_order_number": r.gopos_order_number,
        "created_at": r.created_at,
        "email": r.email,
        "code": r.code,
        "marketing_consent": r.marketing_consent,
        "answers": [
            {
                "id": a.id,
                "product_id": a.product_id,
                "product_name": a.product_name,
                "question_id": a.question_id,
                "question_text": a.question_text,
                "value": a.value,
            }
            for a in answers
        ],
    }


@router.delete("/responses/{response_id}", dependencies=[Depends(_get_current_admin)])
async def delete_response(response_id: int, db: AsyncSession = Depends(get_db)):
    """Usuwa pojedynczą ankietę wraz z jej odpowiedziami (CASCADE)."""
    r = await db.get(SurveyResponse, response_id)
    if not r:
        raise HTTPException(status_code=404, detail="Odpowiedź nie istnieje")
    await db.delete(r)
    await db.commit()
    return {"deleted": response_id}


class ResponsesBulkDelete(BaseModel):
    date_from: str | None = None
    date_to: str | None = None
    confirm_all: bool = False


@router.post("/responses/bulk-delete", dependencies=[Depends(_get_current_admin)])
async def bulk_delete_responses(body: ResponsesBulkDelete, db: AsyncSession = Depends(get_db)):
    """Usuwa WSZYSTKIE ankiety z danego zakresu dat (np. testowe odpowiedzi
    z okresu wdrożenia). Jeśli nie podano żadnego zakresu, wymaga jawnego
    potwierdzenia przez confirm_all=true — zabezpieczenie przed przypadkowym
    wyczyszczeniem całej bazy ankiet."""
    if not body.date_from and not body.date_to and not body.confirm_all:
        raise HTTPException(
            422,
            "Nie podano zakresu dat — aby usunąć WSZYSTKIE ankiety, ustaw confirm_all=true",
        )

    filters = _response_date_filters(body.date_from, body.date_to)

    count_result = await db.execute(select(func.count(SurveyResponse.id)).where(*filters))
    count = count_result.scalar()

    if count > 0:
        await db.execute(sa_delete(SurveyResponse).where(*filters))
        await db.commit()

    return {"deleted": count, "date_from": body.date_from, "date_to": body.date_to}


# ---------- Marketing emails ----------

@router.get("/marketing-emails", dependencies=[Depends(_get_current_admin)])
async def marketing_emails(db: AsyncSession = Depends(get_db)):
    """Zwraca listę unikalnych emaili z wyrażoną zgodą marketingową."""
    result = await db.execute(
        select(SurveyResponse.email, func.max(SurveyResponse.created_at).label("last_survey"))
        .where(SurveyResponse.marketing_consent == True)  # noqa: E712
        .where(SurveyResponse.email.is_not(None))
        .group_by(SurveyResponse.email)
        .order_by(func.max(SurveyResponse.created_at).desc())
    )
    rows = result.all()
    return {"total": len(rows), "emails": [{"email": r.email, "last_survey": r.last_survey} for r in rows]}


@router.get("/marketing-emails/export", dependencies=[Depends(_get_current_admin)])
async def export_marketing_emails(db: AsyncSession = Depends(get_db)):
    """Eksportuje adresy e-mail z wyrażoną zgodą marketingową do pliku CSV
    (email, data ostatniej ankiety) — do zaimportowania w narzędziu mailingowym."""
    result = await db.execute(
        select(SurveyResponse.email, func.max(SurveyResponse.created_at).label("last_survey"))
        .where(SurveyResponse.marketing_consent == True)  # noqa: E712
        .where(SurveyResponse.email.is_not(None))
        .group_by(SurveyResponse.email)
        .order_by(func.max(SurveyResponse.created_at).desc())
    )
    rows = result.all()

    lines = ["email,ostatnia_ankieta"]
    for r in rows:
        last = r.last_survey.strftime("%Y-%m-%d %H:%M") if r.last_survey else ""
        lines.append(f"{r.email},{last}")

    content = "\n".join(lines) + "\n"
    filename = f"emaile_marketingowe_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.csv"
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/marketing-emails/sync-listmonk", dependencies=[Depends(_get_current_admin)])
async def sync_marketing_emails_to_listmonk(db: AsyncSession = Depends(get_db)):
    """Jednorazowy backfill: wysyła WSZYSTKIE historyczne adresy z wyrażoną zgodą
    marketingową do listmonk jednym importem CSV (nowe ankiety synchronizują się
    automatycznie po każdym submit, pojedynczo). Wymaga skonfigurowanego
    LISTMONK_* w .env backendu."""
    from app.services.listmonk import _is_configured, sync_subscribers

    if not _is_configured():
        raise HTTPException(
            status_code=400,
            detail="Listmonk nie jest skonfigurowany — ustaw LISTMONK_URL, LISTMONK_API_USER, "
                   "LISTMONK_API_TOKEN i LISTMONK_LIST_ID w .env backendu i uruchom ./update.sh",
        )

    result = await db.execute(
        select(SurveyResponse.email)
        .where(SurveyResponse.marketing_consent == True)  # noqa: E712
        .where(SurveyResponse.email.is_not(None))
        .distinct()
    )
    emails: list[str] = [row[0] for row in result.all() if row[0]]

    sent = await sync_subscribers(emails)

    return {"total": len(emails), "sent_to_import": sent}


# ---------- Stats ----------

@router.get("/stats/products", dependencies=[Depends(_get_current_admin)])
async def product_stats(
    date_from: str | None = None,
    date_to: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Zagregowane statystyki odpowiedzi per produkt i pytanie.
    Opcjonalnie filtrowane po dacie wypełnienia ankiety (np. żeby wykluczyć
    testowe odpowiedzi z okresu wdrożenia)."""
    filters = _response_date_filters(date_from, date_to)
    query = (
        select(Answer.product_name, Answer.question_text, Answer.value, func.count(Answer.id))
        .where(Answer.product_name != "")
    )
    if filters:
        query = query.join(SurveyResponse, SurveyResponse.id == Answer.response_id).where(*filters)
    query = query.group_by(Answer.product_name, Answer.question_text, Answer.value) \
        .order_by(Answer.product_name, Answer.question_text, Answer.value)
    rows_result = await db.execute(query)
    rows = rows_result.all()

    # Buduj strukturę: {product_name: {question_text: {value: count}}}
    products: dict[str, dict[str, dict[str, int]]] = {}
    for product_name, question_text, value, count in rows:
        if product_name not in products:
            products[product_name] = {}
        if question_text not in products[product_name]:
            products[product_name][question_text] = {}
        products[product_name][question_text][value] = count

    result = []
    for product_name, questions in products.items():
        q_list = []
        product_total = 0
        for question_text, answers in questions.items():
            total = sum(answers.values())
            product_total += total

            # Sprawdź czy to pytanie ratingowe (klucze: "1"–"5")
            keys = set(answers.keys())
            numeric_keys = {str(i) for i in range(1, 6)}
            is_rating = keys.issubset(numeric_keys) and keys.issubset(numeric_keys)

            q_entry: dict = {
                "question_text": question_text,
                "answers": answers,
                "total": total,
            }
            if is_rating:
                weighted = sum(int(v) * c for v, c in answers.items())
                q_entry["avg"] = round(weighted / total, 2) if total else 0

            q_list.append(q_entry)

        result.append({
            "product_name": product_name,
            "total_answers": product_total,
            "questions": q_list,
        })

    # Sortuj malejąco po łącznej liczbie odpowiedzi
    result.sort(key=lambda x: x["total_answers"], reverse=True)
    return result


# ---------- Product cache ----------

@router.get("/products", dependencies=[Depends(_get_current_admin)])
async def list_products(db: AsyncSession = Depends(get_db)):
    """Lista wszystkich produktów w cache wraz z przypisanymi kategoriami."""
    result = await db.execute(
        select(
            ProductCache.id,
            ProductCache.gopos_product_id,
            ProductCache.name,
            ProductCache.category_id,
            Category.name.label("category_name"),
        )
        .outerjoin(Category, Category.id == ProductCache.category_id)
        .order_by(ProductCache.name)
    )
    rows = result.all()
    return [
        {
            "id": r.id,
            "gopos_product_id": r.gopos_product_id,
            "name": r.name,
            "category_id": r.category_id,
            "category_name": r.category_name,
        }
        for r in rows
    ]


class ProductCategoryAssign(BaseModel):
    category_id: int


@router.put("/products/{gopos_product_id}/category", dependencies=[Depends(_get_current_admin)])
async def assign_product_category(
    gopos_product_id: int,
    body: ProductCategoryAssign,
    db: AsyncSession = Depends(get_db),
):
    """Ręcznie przypisuje kategorię do produktu w cache."""
    cat = await db.get(Category, body.category_id)
    if not cat:
        raise HTTPException(status_code=404, detail="Kategoria nie istnieje")

    result = await db.execute(
        select(ProductCache).where(ProductCache.gopos_product_id == gopos_product_id)
    )
    entry = result.scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Produkt nie istnieje w cache")

    entry.category_id = body.category_id
    await db.commit()
    return {"gopos_product_id": gopos_product_id, "category_id": body.category_id, "category_name": cat.name}


# ---------- Debug ----------

@router.post("/products/sync", dependencies=[Depends(_get_current_admin)])
async def sync_items_endpoint(db: AsyncSession = Depends(get_db)):
    """Pobiera wszystkie produkty z GoPOS /items i uzupełnia product_cache."""
    added, updated = await sync_items(db)
    return {"added": added, "updated": updated}


# ---------- Debug ----------

@router.get("/debug/bill/{bill_number}", dependencies=[Depends(_get_current_admin)])
async def debug_bill_endpoint(bill_number: str):
    """Zwraca surowe dane produktów z GoPOS — pomocne przy diagnozowaniu kategorii."""
    return await debug_bill(bill_number)


# ---------- Settings ----------

def _save_uploaded_file(content: bytes, content_type: str, old_filename: str | None) -> str:
    """Zapisuje plik na dysk (UUID name), usuwa stary plik. Zwraca nową nazwę pliku."""
    ext_map = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
    ext = ext_map.get(content_type, ".bin")
    filename = f"{uuid.uuid4().hex}{ext}"
    if old_filename:
        old_path = os.path.join(UPLOAD_DIR, old_filename)
        if os.path.exists(old_path):
            os.remove(old_path)
    with open(os.path.join(UPLOAD_DIR, filename), "wb") as f:
        f.write(content)
    return filename


async def _get_or_create_settings(db: AsyncSession) -> AppSettings:
    result = await db.execute(select(AppSettings).where(AppSettings.id == 1))
    row = result.scalar_one_or_none()
    if row is None:
        row = AppSettings(id=1)
        db.add(row)
        await db.flush()
    return row


@router.get("/settings", dependencies=[Depends(_get_current_admin)])
async def get_admin_settings(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(AppSettings).where(AppSettings.id == 1))
    row = result.scalar_one_or_none()
    if row is None:
        return {"logo_filename": None, "receipt_image_filename": None, "receipt_instructions": None, "global_category_id": None}
    return {
        "logo_filename": row.logo_filename,
        "receipt_image_filename": row.receipt_image_filename,
        "receipt_instructions": row.receipt_instructions,
        "global_category_id": row.global_category_id,
        "updated_at": row.updated_at,
    }


@router.post("/settings/logo", dependencies=[Depends(_get_current_admin)])
async def upload_logo(file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    if file.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(422, "Niedozwolony typ pliku. Użyj JPG, PNG, WebP lub GIF.")
    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(422, "Plik za duży (max 5 MB).")
    row = await _get_or_create_settings(db)
    row.logo_filename = _save_uploaded_file(content, file.content_type, row.logo_filename)
    await db.commit()
    return {"logo_filename": row.logo_filename}


@router.delete("/settings/logo", dependencies=[Depends(_get_current_admin)])
async def delete_logo(db: AsyncSession = Depends(get_db)):
    row = await _get_or_create_settings(db)
    if row.logo_filename:
        path = os.path.join(UPLOAD_DIR, row.logo_filename)
        if os.path.exists(path):
            os.remove(path)
        row.logo_filename = None
        await db.commit()
    return {"logo_filename": None}


@router.post("/settings/receipt-image", dependencies=[Depends(_get_current_admin)])
async def upload_receipt_image(file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    if file.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(422, "Niedozwolony typ pliku. Użyj JPG, PNG, WebP lub GIF.")
    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(422, "Plik za duży (max 5 MB).")
    row = await _get_or_create_settings(db)
    row.receipt_image_filename = _save_uploaded_file(content, file.content_type, row.receipt_image_filename)
    await db.commit()
    return {"receipt_image_filename": row.receipt_image_filename}


@router.delete("/settings/receipt-image", dependencies=[Depends(_get_current_admin)])
async def delete_receipt_image(db: AsyncSession = Depends(get_db)):
    row = await _get_or_create_settings(db)
    if row.receipt_image_filename:
        path = os.path.join(UPLOAD_DIR, row.receipt_image_filename)
        if os.path.exists(path):
            os.remove(path)
        row.receipt_image_filename = None
        await db.commit()
    return {"receipt_image_filename": None}


@router.put("/settings/instructions", dependencies=[Depends(_get_current_admin)])
async def update_instructions(body: InstructionsUpdate, db: AsyncSession = Depends(get_db)):
    row = await _get_or_create_settings(db)
    row.receipt_instructions = body.text or None
    await db.commit()
    return {"receipt_instructions": row.receipt_instructions}


class GlobalCategoryUpdate(BaseModel):
    category_id: int | None = None


@router.put("/settings/global-category", dependencies=[Depends(_get_current_admin)])
async def update_global_category(body: GlobalCategoryUpdate, db: AsyncSession = Depends(get_db)):
    """Ustawia (lub czyści, przy category_id=None) kategorię zbiorczą — jej aktywne
    pytania są dodawane na końcu KAŻDEJ ankiety, niezależnie od zamówionych produktów
    (np. ogólne pytania o obsłudze klienta)."""
    if body.category_id is not None:
        cat = await db.get(Category, body.category_id)
        if not cat:
            raise HTTPException(status_code=404, detail="Kategoria nie istnieje")
    row = await _get_or_create_settings(db)
    row.global_category_id = body.category_id
    await db.commit()
    return {"global_category_id": row.global_category_id}


# ---------- Import pytań ----------

def _parse_question_type(raw: str) -> tuple[str, list[str] | None]:
    """Parsuje typ pytania z formatu tekstowego. Zwraca (type, options)."""
    raw = raw.strip().lower()
    if raw == "ocena":
        return "rating", None
    if raw == "tak/nie":
        return "yesno", None
    if raw == "tekst":
        return "text", None
    if raw.startswith("wybor:"):
        opts = [o.strip() for o in raw[6:].split(",") if o.strip()]
        if not opts:
            raise ValueError("Typ 'wybor' wymaga co najmniej jednej opcji")
        return "choice", opts
    raise ValueError(f"Nieznany typ '{raw}' — użyj: ocena, tak/nie, tekst, wybor: opcja1, opcja2")


@router.post("/import/questions", dependencies=[Depends(_get_current_admin)])
async def import_questions(request: Request, db: AsyncSession = Depends(get_db)):
    """Importuje pytania z pliku tekstowego.

    Format:
        KATEGORIA: Nazwa kategorii
        Treść pytania | typ

    Typy: ocena, tak/nie, tekst, wybor: opcja1, opcja2
    Linie zaczynające się od # są ignorowane.
    """
    body_bytes = await request.body()
    try:
        content = body_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(422, "Plik musi być w kodowaniu UTF-8")

    # Załaduj wszystkie kategorie raz
    cats_result = await db.execute(select(Category))
    categories = {c.name.lower(): c for c in cats_result.scalars().all()}

    imported = 0
    skipped = 0
    errors: list[dict] = []
    current_category: Category | None = None
    position_counter = 0

    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip()

        # Pomiń komentarze, puste linie i separatory
        if not line or line.startswith("#") or line == "---":
            continue

        # Nagłówek kategorii
        if line.upper().startswith("KATEGORIA:"):
            cat_name = line[10:].strip()
            current_category = categories.get(cat_name.lower())
            if current_category is None:
                errors.append({"line": line_no, "message": f"Kategoria '{cat_name}' nie istnieje w systemie"})
            else:
                position_counter = 0
            continue

        # Linia pytania: Treść | typ
        if "|" not in line:
            errors.append({"line": line_no, "message": f"Brak separatora '|' — oczekiwano: Treść pytania | typ"})
            skipped += 1
            continue

        if current_category is None:
            errors.append({"line": line_no, "message": "Pytanie przed deklaracją KATEGORIA"})
            skipped += 1
            continue

        parts = line.split("|", maxsplit=1)
        text = parts[0].strip()
        type_raw = parts[1].strip()

        if not text:
            errors.append({"line": line_no, "message": "Treść pytania jest pusta"})
            skipped += 1
            continue

        try:
            q_type, q_options = _parse_question_type(type_raw)
        except ValueError as e:
            errors.append({"line": line_no, "message": str(e)})
            skipped += 1
            continue

        db.add(Question(
            category_id=current_category.id,
            text=text,
            type=q_type,
            options=q_options,
            position=position_counter,
            active=True,
        ))
        position_counter += 1
        imported += 1

    await db.commit()
    return {"imported": imported, "skipped": skipped, "errors": errors}


# ---------- Eksport pytań ----------

def _format_question_type(q_type: str, options: list[str] | None) -> str:
    """Odwraca _parse_question_type — zamienia typ pytania z powrotem na zapis tekstowy."""
    if q_type == "rating":
        return "ocena"
    if q_type == "yesno":
        return "tak/nie"
    if q_type == "text":
        return "tekst"
    if q_type == "choice":
        return f"wybor: {', '.join(options or [])}"
    return q_type


@router.get("/export/questions", dependencies=[Depends(_get_current_admin)])
async def export_questions(db: AsyncSession = Depends(get_db)):
    """Eksportuje wszystkie pytania ze wszystkich kategorii do pliku .txt
    w formacie identycznym z importem — plik można od razu wgrać ponownie."""
    cats_result = await db.execute(select(Category).order_by(Category.name))
    categories = cats_result.scalars().all()

    lines: list[str] = [
        "# Ankiety GoPOS — eksport pytań",
        f"# Wygenerowano: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        "# Ten plik ma format kompatybilny z importem (zakładka Import pytań).",
        "# Pytania nieaktywne są oznaczone prefiksem '# [NIEAKTYWNE]' i NIE zostaną",
        "# zaimportowane ponownie w tej formie — usuń prefiks, aby je przywrócić.",
        "",
    ]

    any_questions = False
    for cat in categories:
        q_result = await db.execute(
            select(Question)
            .where(Question.category_id == cat.id)
            .order_by(Question.position, Question.id)
        )
        questions = q_result.scalars().all()
        if not questions:
            continue
        any_questions = True
        lines.append(f"KATEGORIA: {cat.name}")
        lines.append("---")
        for q in questions:
            type_str = _format_question_type(q.type, q.options)
            line = f"{q.text} | {type_str}"
            if not q.active:
                line = f"# [NIEAKTYWNE] {line}"
            lines.append(line)
        lines.append("")

    if not any_questions:
        lines.append("# Brak pytań w systemie.")

    content = "\n".join(lines) + "\n"
    filename = f"pytania_export_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.txt"
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
