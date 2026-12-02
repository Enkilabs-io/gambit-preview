/* Gambit report theme: Light / Dark choice. Loaded from the same site, so the
   page keeps a strict Content-Security-Policy with no inline script. */
(function () {
  var KEY = "gambit-theme";
  var root = document.documentElement;
  var saved = null;
  try {
    saved = window.localStorage.getItem(KEY);
  } catch (e) {
    saved = null;
  }
  if (saved !== "light" && saved !== "dark") {
    saved = null;
  }
  var query = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function current() {
    return saved || (query && query.matches ? "dark" : "light");
  }

  function chrome(theme) {
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute("content", theme === "dark" ? "#0A0D12" : "#F4EDDE");
    }
  }

  function paint() {
    var theme = current();
    root.setAttribute("data-theme", theme);
    var buttons = document.querySelectorAll("[data-theme-choice]");
    for (var i = 0; i < buttons.length; i++) {
      var on = buttons[i].getAttribute("data-theme-choice") === theme;
      buttons[i].setAttribute("aria-pressed", on ? "true" : "false");
    }
    chrome(theme);
    /* The switch stays hidden until its pressed state is right. */
    if (root.className.indexOf("js-ready") < 0) {
      root.className += (root.className ? " " : "") + "js-ready";
    }
  }

  root.setAttribute("data-theme", current());
  chrome(current());

  function onSystemChange() {
    if (!saved) {
      paint();
    }
  }
  if (query && query.addEventListener) {
    query.addEventListener("change", onSystemChange);
  } else if (query && query.addListener) {
    query.addListener(onSystemChange);
  }

  document.addEventListener("DOMContentLoaded", function () {
    var buttons = document.querySelectorAll("[data-theme-choice]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].addEventListener("click", function (event) {
        var choice = event.currentTarget.getAttribute("data-theme-choice");
        if (choice !== "light" && choice !== "dark") {
          return;
        }
        saved = choice;
        try {
          window.localStorage.setItem(KEY, choice);
        } catch (e) {
          /* storage blocked: the choice still applies to this page view */
        }
        paint();
      });
    }
    paint();
  });
})();
