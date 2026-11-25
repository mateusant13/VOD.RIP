/** First-run onboarding flag — the one live piece of the old flag layer. */
const LS_ONBOARDED = 'vodrip.onboardingDone';

export function hasCompletedOnboarding(): boolean {
  try { return localStorage.getItem(LS_ONBOARDED) === '1'; } catch { return false; }
}
export function markOnboardingDone(): void {
  try { localStorage.setItem(LS_ONBOARDED, '1'); } catch { /* ignore */ }
}
export function resetOnboarding(): void {
  try { localStorage.removeItem(LS_ONBOARDED); } catch { /* ignore */ }
}
