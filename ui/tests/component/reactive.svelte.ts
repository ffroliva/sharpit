/** Props a test can change after mount. */
export function reactive<T extends object>(value: T): T {
  const state = $state(value);
  return state;
}
