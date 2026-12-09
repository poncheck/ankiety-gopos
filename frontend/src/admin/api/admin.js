const BASE = "/api/admin";

function getToken() {
  return localStorage.getItem("admin_token");
}

async function apiFetch(path, options = {}) {
  const token = getToken();
  const res = await fetch(BASE + path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...options.headers,
    },
  });

  if (res.status === 401) {
    localStorage.removeItem("admin_token");
    window.location.href = "/admin/login";
    throw new Error("Sesja wygasła");
  }

  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.detail || `Błąd ${res.status}`);
  }

  return res.json();
}

export async function login(username, password) {
  const data = await fetch(BASE + "/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (!data.ok) throw new Error("Błędne dane logowania");
  const json = await data.json();
  localStorage.setItem("admin_token", json.access_token);
}

export const getCategories = () => apiFetch("/categories");
export const syncCategories = () => apiFetch("/categories/sync", { method: "POST" });
export const updateCategoryExclusion = (id, excluded) =>
  apiFetch(`/categories/${id}/exclusion`, { method: "PUT", body: JSON.stringify({ excluded_from_survey: excluded }) });

export const getQuestions = (categoryId) => apiFetch(`/categories/${categoryId}/questions`);
export const createQuestion = (categoryId, body) =>
  apiFetch(`/categories/${categoryId}/questions`, { method: "POST", body: JSON.stringify(body) });
export const updateQuestion = (id, body) =>
  apiFetch(`/questions/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const deleteQuestion = (id) => apiFetch(`/questions/${id}`, { method: "DELETE" });

export const getResponses = (page = 0, dateFrom = "", dateTo = "") => {
  const params = new URLSearchParams({ page, size: 20 });
  if (dateFrom) params.set("date_from", dateFrom);
  if (dateTo) params.set("date_to", dateTo);
  return apiFetch(`/responses?${params.toString()}`);
};
export const getResponse = (id) => apiFetch(`/responses/${id}`);
export const deleteResponse = (id) => apiFetch(`/responses/${id}`, { method: "DELETE" });
export const bulkDeleteResponses = (dateFrom, dateTo, confirmAll = false) =>
  apiFetch("/responses/bulk-delete", {
    method: "POST",
    body: JSON.stringify({ date_from: dateFrom || null, date_to: dateTo || null, confirm_all: confirmAll }),
  });
export const getProductStats = (dateFrom = "", dateTo = "") => {
  const params = new URLSearchParams();
  if (dateFrom) params.set("date_from", dateFrom);
  if (dateTo) params.set("date_to", dateTo);
  const qs = params.toString();
  return apiFetch(`/stats/products${qs ? `?${qs}` : ""}`);
};
export const getMarketingEmails = () => apiFetch("/marketing-emails");

// --- Settings helpers ---
async function uploadFile(path, file) {
  const token = getToken();
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(BASE + path, {
    method: "POST",
    headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    body: form,
  });
  if (res.status === 401) {
    localStorage.removeItem("admin_token");
    window.location.href = "/admin/login";
    throw new Error("Sesja wygasła");
  }
  if (!res.ok) {
    const d = await res.json().catch(() => ({}));
    throw new Error(d.detail || "Błąd przesyłania");
  }
  return res.json();
}

export const getAdminSettings = () => apiFetch("/settings");
export const updateInstructions = (text) =>
  apiFetch("/settings/instructions", { method: "PUT", body: JSON.stringify({ text }) });
export const updateGlobalCategory = (categoryId) =>
  apiFetch("/settings/global-category", { method: "PUT", body: JSON.stringify({ category_id: categoryId }) });
export const uploadLogo = (file) => uploadFile("/settings/logo", file);
export const deleteLogo = () => apiFetch("/settings/logo", { method: "DELETE" });
export const uploadReceiptImage = (file) => uploadFile("/settings/receipt-image", file);
export const deleteReceiptImage = () => apiFetch("/settings/receipt-image", { method: "DELETE" });

// --- Import pytań ---
export const importQuestions = (text) =>
  apiFetch("/import/questions", {
    method: "POST",
    headers: { "Content-Type": "text/plain" },
    body: text,
  });

// --- Eksport pytań ---
export async function exportQuestions() {
  const token = getToken();
  const res = await fetch(BASE + "/export/questions", {
    headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}) },
  });
  if (res.status === 401) {
    localStorage.removeItem("admin_token");
    window.location.href = "/admin/login";
    throw new Error("Sesja wygasła");
  }
  if (!res.ok) {
    const d = await res.json().catch(() => ({}));
    throw new Error(d.detail || "Błąd eksportu");
  }
  const blob = await res.blob();
  const disposition = res.headers.get("Content-Disposition") || "";
  const match = disposition.match(/filename="?([^"]+)"?/);
  const filename = match ? match[1] : "pytania_export.txt";
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

// --- Email marketingowe ---
export async function exportMarketingEmails() {
  const token = getToken();
  const res = await fetch(BASE + "/marketing-emails/export", {
    headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}) },
  });
  if (res.status === 401) {
    localStorage.removeItem("admin_token");
    window.location.href = "/admin/login";
    throw new Error("Sesja wygasła");
  }
  if (!res.ok) {
    const d = await res.json().catch(() => ({}));
    throw new Error(d.detail || "Błąd eksportu");
  }
  const blob = await res.blob();
  const disposition = res.headers.get("Content-Disposition") || "";
  const match = disposition.match(/filename="?([^"]+)"?/);
  const filename = match ? match[1] : "emaile_marketingowe.csv";
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

export const syncMarketingEmailsToListmonk = () =>
  apiFetch("/marketing-emails/sync-listmonk", { method: "POST" });

// --- Użytkownicy ---
export const getUsers = () => apiFetch("/users");
export const createUser = (username, password) =>
  apiFetch("/users", { method: "POST", body: JSON.stringify({ username, password }) });
export const deleteUser = (id) => apiFetch(`/users/${id}`, { method: "DELETE" });
export const changePassword = (id, new_password) =>
  apiFetch(`/users/${id}/password`, { method: "PUT", body: JSON.stringify({ new_password }) });
