/** The query naming this page's own GitHub callback, so a sign-in from 3000, 3011 or
 *  production returns where it started; GitHub accepts only callbacks the App registers. */
export function githubCallbackQuery(): string {
  return new URLSearchParams({ callback: `${window.location.origin}/github/callback` }).toString();
}
