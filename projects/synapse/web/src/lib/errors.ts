export function errorMessage(error: unknown, fallback = 'Request failed.'): string {
  const candidate = error as {
    response?: { data?: { detail?: string; error?: { message?: string } } };
    message?: string;
  };
  return candidate.response?.data?.error?.message
    ?? candidate.response?.data?.detail
    ?? candidate.message
    ?? fallback;
}
