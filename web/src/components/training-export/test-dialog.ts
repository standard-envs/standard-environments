/** Supply the two browser dialog methods missing in jsdom and restore the prototype after the test. */
export function installTestDialog() {
  const dialog = HTMLDialogElement.prototype;
  if (typeof dialog.showModal === "function") return () => {};
  dialog.showModal = function () { this.open = true; };
  dialog.close = function () { this.open = false; };
  return () => {
    Reflect.deleteProperty(dialog, "showModal");
    Reflect.deleteProperty(dialog, "close");
  };
}
