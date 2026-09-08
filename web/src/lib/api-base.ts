export const API_BASE_URL = process.env.NEXT_PUBLIC_GE_AUTH_BACKEND === "oidc"
  ? "/api/ge"
  : (process.env.NEXT_PUBLIC_GE_API_URL ?? "http://localhost:8000").replace(/\/$/, "");
