// Runs gambit/pages_static/theme.js against a tiny fake DOM, with no browser.
// Used by tests/test_nocode.py (skipped there when node is not installed).
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC = fs.readFileSync(path.join(__dirname, "..", "gambit", "pages_static", "theme.js"), "utf8");
let failures = 0;
function check(name, ok) {
  console.log((ok ? "  ok  " : "  FAIL  ") + name);
  if (!ok) failures += 1;
}

function boot(opts) {
  opts = opts || {};
  const attrs = {};
  const root = {
    className: "",
    setAttribute(k, v) { attrs[k] = v; },
    getAttribute(k) { return attrs[k]; },
  };
  const mkButton = (choice) => {
    const a = { "data-theme-choice": choice, "aria-pressed": "false" };
    const handlers = {};
    return {
      a, handlers,
      getAttribute(k) { return a[k]; },
      setAttribute(k, v) { a[k] = v; },
      addEventListener(t, f) { handlers[t] = f; },
      click() { handlers.click({ currentTarget: this }); },
    };
  };
  const buttons = [mkButton("light"), mkButton("dark")];
  const meta = { c: "#F4EDDE", setAttribute(k, v) { if (k === "content") this.c = v; } };
  const listeners = {};
  const store = Object.assign({}, opts.saved ? { "gambit-theme": opts.saved } : {});
  const media = { matches: !!opts.systemDark, handlers: [], legacy: false };
  media.addEventListener = opts.legacyMedia ? undefined : (t, f) => media.handlers.push(f);
  media.addListener = (f) => media.handlers.push(f);
  const document = {
    documentElement: root,
    querySelectorAll: (sel) => (sel === "[data-theme-choice]" ? buttons : []),
    querySelector: (sel) => (sel.indexOf("theme-color") >= 0 ? meta : null),
    addEventListener: (t, f) => { listeners[t] = f; },
  };
  const localStorage = opts.blockedStorage
    ? { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); } }
    : { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } };
  const window = { localStorage, matchMedia: () => media };
  vm.runInNewContext(SRC, { window, document });
  return {
    attrs, root, buttons, meta, store, media,
    ready() { listeners.DOMContentLoaded(); },
    setSystem(dark) { media.matches = dark; media.handlers.forEach((f) => f()); },
  };
}

let p = boot({ systemDark: true });
check("no saved choice and a dark device starts dark", p.attrs["data-theme"] === "dark");
check("theme-color follows before the DOM is ready", p.meta.c === "#0A0D12");
check("the switch is not revealed before the DOM is ready", p.root.className.indexOf("js-ready") < 0);
p.ready();
check("after the DOM is ready the dark button is pressed", p.buttons[1].a["aria-pressed"] === "true" && p.buttons[0].a["aria-pressed"] === "false");
check("the switch is revealed once the pressed state is set", p.root.className.indexOf("js-ready") >= 0);
p.buttons[0].click();
check("choosing Light applies and saves it", p.attrs["data-theme"] === "light" && p.store["gambit-theme"] === "light");
check("choosing Light updates pressed state and theme-color", p.buttons[0].a["aria-pressed"] === "true" && p.buttons[1].a["aria-pressed"] === "false" && p.meta.c === "#F4EDDE");
p.setSystem(false); p.setSystem(true);
check("a device change is ignored once a choice is saved", p.attrs["data-theme"] === "light");

p = boot({ saved: "dark", systemDark: false });
check("a saved Dark choice beats a light device", p.attrs["data-theme"] === "dark");
p = boot({ saved: "light", systemDark: true });
check("a saved Light choice beats a dark device", p.attrs["data-theme"] === "light");
p = boot({ saved: "purple", systemDark: true });
check("an unknown saved value is ignored", p.attrs["data-theme"] === "dark");

p = boot({ systemDark: false }); p.ready();
p.setSystem(true);
check("with no saved choice the page follows a device change", p.attrs["data-theme"] === "dark" && p.buttons[1].a["aria-pressed"] === "true");
check("a device change alone saves nothing", !("gambit-theme" in p.store));

p = boot({ systemDark: false, legacyMedia: true }); p.ready();
p.setSystem(true);
check("older browsers (addListener only) still follow the device", p.attrs["data-theme"] === "dark");

p = boot({ blockedStorage: true, systemDark: false }); p.ready();
check("blocked storage does not break loading", p.attrs["data-theme"] === "light");
p.buttons[1].click();
check("blocked storage still switches the current page", p.attrs["data-theme"] === "dark" && p.buttons[1].a["aria-pressed"] === "true");

process.exit(failures ? 1 : 0);
