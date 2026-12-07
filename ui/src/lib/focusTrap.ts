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

/**
 * Checks whether focus can safely return to a previously saved opener element.
 * Ported from BootUI `AdvisorRuleResults.vue` (`canRestoreFocus`).
 */
export function canRestoreFocus(element: HTMLElement | null): element is HTMLElement {
  if (
    !element?.isConnected ||
    element.matches(':disabled, [aria-disabled="true"]') ||
    element.closest('[hidden], [inert]')
  ) {
    return false;
  }
  for (let ancestor: HTMLElement | null = element; ancestor; ancestor = ancestor.parentElement) {
    const style = getComputedStyle(ancestor);
    if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') return false;
  }
  return true;
}
