export interface AuthModeOut {
  mode: "single" | "multi";
}

export interface TokenResponse {
  access_token: string;
  token_type: "bearer";
}

export interface UserOut {
  id: number;
  email: string;
}
