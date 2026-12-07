/* SonicAttend Day / Night Theme Controller */
(function (global) {
  "use strict";

  const STORAGE_KEY = "color-scheme";

  function ensureMeta() {
    let meta = document.querySelector('meta[name="color-scheme"]');
    if (!meta) {
      meta = document.createElement("meta");
      meta.name = "color-scheme";
      meta.content = "light dark";
      document.head.appendChild(meta);
    }
    return meta;
  }

  function getStoredScheme() {
    try {
      const v = localStorage.getItem(STORAGE_KEY);
      return v === "light" || v === "dark" ? v : null;
    } catch (e) {
      return null;
    }
  }

  function getSystemScheme() {
    try {
      return global.matchMedia && global.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
    } catch (e) {
      return "dark";
    }
  }

  function getEffectiveScheme() {
    return getStoredScheme() || getSystemScheme();
  }

  function injectThemeStyles() {
    if (document.getElementById("sonic-theme-styles")) return;
    const style = document.createElement("style");
    style.id = "sonic-theme-styles";
    style.textContent = `
      :root {
        color-scheme: light dark;
      }
      :root:has(> head > meta[name="color-scheme"][content="dark"]) {
        color-scheme: dark;
      }
      :root:has(> head > meta[name="color-scheme"][content="light"]) {
        color-scheme: light;
      }

      /* Smooth Slow-Motion Transitions & Cross-Document Sliding */
      @media (prefers-reduced-motion: no-preference) {
        @view-transition {
          navigation: auto;
        }
        ::view-transition-old(root) {
          animation: 480ms cubic-bezier(0.22, 1, 0.36, 1) both sa-vt-out;
        }
        ::view-transition-new(root) {
          animation: 560ms cubic-bezier(0.22, 1, 0.36, 1) both sa-vt-in;
        }
        .sa-fade-up {
          animation: sa-fade-up 780ms cubic-bezier(0.22, 1, 0.36, 1) both;
        }
        .sa-delay-1 { animation-delay: 110ms; }
        .sa-delay-2 { animation-delay: 220ms; }
        .sa-delay-3 { animation-delay: 330ms; }
        .sa-slide-in-right {
          animation: sa-slide-right 480ms cubic-bezier(0.22, 1, 0.36, 1) both;
        }
        .sa-slide-in-left {
          animation: sa-slide-left 480ms cubic-bezier(0.22, 1, 0.36, 1) both;
        }
        .sa-card {
          transition: transform 380ms cubic-bezier(0.22, 1, 0.36, 1), border-color 320ms ease, box-shadow 380ms ease, background-color 380ms ease;
        }
        .sa-card:hover {
          transform: translateY(-2px);
        }
      }

      @keyframes sa-vt-out {
        to { opacity: 0; transform: translateX(-18px); }
      }
      @keyframes sa-vt-in {
        from { opacity: 0; transform: translateX(22px); }
      }
      @keyframes sa-fade-up {
        from { opacity: 0; transform: translateY(18px); }
        to { opacity: 1; transform: translateY(0); }
      }
      @keyframes sa-slide-right {
        from { opacity: 0; transform: translateX(22px); }
        to { opacity: 1; transform: translateX(0); }
      }
      @keyframes sa-slide-left {
        from { opacity: 0; transform: translateX(-22px); }
        to { opacity: 1; transform: translateX(0); }
      }

      body, header, aside, footer, main section, input, select, button, a {
        transition: background-color 420ms ease, color 320ms ease, border-color 320ms ease;
      }

      /* Restrain loud decorative blur blobs so UI looks clean and intentional */
      .blur-3xl, [class*="blur-[1"] {
        opacity: 0.16 !important;
      }

      /* Obsidian + Warm Amber/Orange Night Theme (Matching REDSUN Reference) */
      html.dark body,
      html.dark .bg-background,
      html.dark .bg-surface {
        background-color: #07080b !important;
        color: #f4f4f5 !important;
      }
      html.dark header,
      html.dark aside,
      html.dark footer {
        background-color: rgba(10, 11, 15, 0.9) !important;
        border-color: rgba(255, 255, 255, 0.08) !important;
      }
      html.dark [class*="bg-surface-container-low"],
      html.dark [class*="bg-surface-container-lowest"],
      html.dark [class*="bg-slate-900"],
      html.dark [class*="bg-slate-950"] {
        background-color: #101217 !important;
        border-color: rgba(255, 255, 255, 0.08) !important;
      }
      html.dark [class*="bg-surface-container-high"],
      html.dark [class*="bg-surface-container-highest"],
      html.dark [class*="bg-slate-800"] {
        background-color: #161820 !important;
        border-color: rgba(255, 255, 255, 0.09) !important;
      }
      html.dark .sa-card:hover {
        border-color: rgba(249, 115, 22, 0.4) !important;
        box-shadow: 0 12px 36px -12px rgba(249, 115, 22, 0.16) !important;
      }
      html.dark input,
      html.dark select,
      html.dark textarea {
        background-color: #0a0b0f !important;
        border-color: rgba(255, 255, 255, 0.11) !important;
        color: #f4f4f5 !important;
      }
      html.dark input:focus,
      html.dark select:focus,
      html.dark textarea:focus {
        border-color: #f97316 !important;
        box-shadow: 0 0 0 1px rgba(249, 115, 22, 0.35) !important;
      }
      html.dark form button[type="submit"],
      html.dark #btn-google-complete,
      html.dark #btn-google-lec-complete {
        background: linear-gradient(180deg, #fb923c 0%, #ea580c 100%) !important;
        color: #ffffff !important;
        box-shadow: 0 6px 24px -6px rgba(249, 115, 22, 0.55) !important;
      }
      html.dark form button[type="submit"]:hover {
        filter: brightness(1.06);
      }

      /* Day (Light) Mode Palette */
      html.light-theme body {
        background-color: #f1f5f9 !important;
        color: #0f172a !important;
      }
      html.light-theme header,
      html.light-theme aside,
      html.light-theme footer {
        background-color: rgba(255, 255, 255, 0.92) !important;
        border-color: #cbd5e1 !important;
        color: #0f172a !important;
      }
      html.light-theme [class*="bg-slate-900"],
      html.light-theme [class*="bg-slate-950"],
      html.light-theme [class*="bg-[#0b1326]"],
      html.light-theme [class*="bg-surface-container"],
      html.light-theme [class*="bg-surface"] {
        background-color: #ffffff !important;
        border-color: #cbd5e1 !important;
      }
      html.light-theme [class*="bg-surface-container-highest"],
      html.light-theme [class*="bg-slate-800"] {
        background-color: #f1f5f9 !important;
      }
      html.light-theme .text-white,
      html.light-theme .text-slate-100,
      html.light-theme .text-slate-200,
      html.light-theme .text-on-surface {
        color: #0f172a !important;
      }
      html.light-theme .text-slate-300,
      html.light-theme .text-slate-400,
      html.light-theme .text-slate-500,
      html.light-theme .text-on-surface-variant {
        color: #475569 !important;
      }
      html.light-theme .text-secondary {
        color: #047857 !important;
      }
      html.light-theme .text-tertiary {
        color: #0369a1 !important;
      }
      html.light-theme .text-primary {
        color: #4338ca !important;
      }
      html.light-theme input,
      html.light-theme select,
      html.light-theme textarea {
        background-color: #ffffff !important;
        color: #0f172a !important;
        border-color: #cbd5e1 !important;
      }
      html.light-theme input::placeholder {
        color: #94a3b8 !important;
      }
      html.light-theme button[type="submit"],
      html.light-theme a.bg-purple-600,
      html.light-theme a.bg-emerald-500 {
        color: #ffffff !important;
      }
      html.light-theme a.bg-emerald-500,
      html.light-theme a.bg-emerald-400 {
        color: #052e16 !important;
      }
      html.light-theme #sonic-theme-toggle {
        background-color: #e2e8f0 !important;
        color: #0f172a !important;
        border-color: #cbd5e1 !important;
      }
      #sonic-theme-toggle {
        display: inline-flex;
        align-items: center;
        gap: 0.35rem;
        padding: 0.4rem 0.65rem;
        border-radius: 0.65rem;
        font-size: 0.75rem;
        font-weight: 600;
        cursor: pointer;
        border: 1px solid rgba(148, 163, 184, 0.3);
        background: rgba(15, 23, 42, 0.75);
        color: #e2e8f0;
        transition: background-color 0.15s ease, border-color 0.15s ease;
        flex-shrink: 0;
      }
      #sonic-theme-toggle:hover {
        border-color: rgba(78, 222, 163, 0.6);
      }
    `;
    document.head.appendChild(style);
  }

  function updateButtonUI(effective) {
    const btn = document.getElementById("sonic-theme-toggle");
    if (!btn) return;
    const isLight = effective === "light";
    btn.setAttribute("aria-pressed", String(isLight));
    btn.setAttribute("aria-label", isLight ? "Switch to night mode" : "Switch to day mode");
    btn.title = isLight ? "Switch to Night Mode" : "Switch to Day Mode";
    btn.innerHTML = isLight
      ? '<span class="material-symbols-outlined text-[16px]" aria-hidden="true">dark_mode</span><span class="hidden sm:inline">Night</span>'
      : '<span class="material-symbols-outlined text-[16px]" aria-hidden="true">light_mode</span><span class="hidden sm:inline">Day</span>';
  }

  function applyTheme() {
    const stored = getStoredScheme();
    const meta = ensureMeta();
    meta.content = stored || "light dark";
    const effective = stored || getSystemScheme();
    const root = document.documentElement;
    root.classList.toggle("dark", effective === "dark");
    root.classList.toggle("light-theme", effective === "light");
    updateButtonUI(effective);
  }

  function toggleTheme() {
    const current = getEffectiveScheme();
    const target = current === "dark" ? "light" : "dark";
    const sys = getSystemScheme();
    try {
      if (target === sys) {
        localStorage.removeItem(STORAGE_KEY);
      } else {
        localStorage.setItem(STORAGE_KEY, target);
      }
    } catch (e) {}
    applyTheme();
  }

  injectThemeStyles();
  applyTheme();

  global.addEventListener("DOMContentLoaded", () => {
    applyTheme();
    const btn = document.getElementById("sonic-theme-toggle");
    if (btn) {
      btn.addEventListener("click", toggleTheme);
    }
  });

  global.addEventListener("storage", (e) => {
    if (e.key === STORAGE_KEY) applyTheme();
  });

  if (global.matchMedia) {
    try {
      global.matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => {
        if (!getStoredScheme()) applyTheme();
      });
    } catch (e) {}
  }

  global.SonicTheme = { toggle: toggleTheme, apply: applyTheme };
})(window);
