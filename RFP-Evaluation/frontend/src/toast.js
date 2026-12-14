// A tiny notifier: any component calls notify("..."), the App shows it for a few seconds.
const listeners = new Set();

export function notify(message) {
  listeners.forEach((fn) => fn(message));
}

export function onNotify(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}
