/**
 * Minimal focus trap so keyboard users cannot tab out of an open drawer.
 * Ported from BootUI `LiveActivity.vue` (`trapFocus`).
 */
export function trapTab(root: HTMLElement, event: KeyboardEvent): void {
  if (event.key !== 'Tab') return;
  // Native controls can still have a negative tabindex, and hidden descendants may remain mounted.
  const tabbable = [...root.querySelectorAll('a[href], button, input, select, textarea, [tabindex]')].filter(
    (element): element is HTMLElement =>
      element instanceof HTMLElement &&
      element.tabIndex >= 0 &&
      !element.matches(':disabled') &&
      !element.closest('[inert]') &&
      element.getClientRects().length > 0 &&
      getComputedStyle(element).visibility === 'visible',
  );
  if (!tabbable.length) return;
  const first = tabbable[0]!;
  const last = tabbable[tabbable.length - 1]!;
  const active = document.activeElement;
  // Recover focus that fell to the page without intercepting native scroll stops inside the drawer.
  const outsideDrawer = !root.contains(active);
  if (event.shiftKey && (active === first || active === root || outsideDrawer)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (active === last || outsideDrawer)) {
    event.preventDefault();
    first.focus();
  }
}
