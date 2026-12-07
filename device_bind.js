/* SonicAttend Shared Device Fingerprinting & Google Sign-In Helper */
(function (global) {
  "use strict";

  function fnv1a32(str, seed) {
    let h = (seed >>> 0) || 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return h >>> 0;
  }

  function computeTraitsHash() {
    const nav = global.navigator || {};
    const scr = global.screen || {};
    const sw = Number(scr.width || 0);
    const sh = Number(scr.height || 0);
    // Keep resolution orientation-independent so portrait <-> landscape never changes device ID
    const screenNorm = Math.min(sw, sh) + "x" + Math.max(sw, sh);

    let tz = "";
    try {
      tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
    } catch (e) {}

    // Exclude volatile browser traits (minor browser versions, devicePixelRatio, canvas pixels, crypto.subtle)
    // so page refreshes, HTTP LAN (10.x.x.x), localhost, and HTTPS always compute the exact same ID on one device.
    const uaCore = String(nav.userAgent || "").replace(/\/\d+(\.\d+)*/g, "");
    const traits = [
      uaCore,
      nav.platform || "",
      nav.language || "",
      String(nav.hardwareConcurrency || ""),
      String(nav.maxTouchPoints || 0),
      screenNorm,
      tz
    ].join("|");

    const h1 = fnv1a32(traits, 0x811c9dc5).toString(16).toUpperCase().padStart(8, "0");
    const h2 = fnv1a32("SA:" + traits, 0x9e3779b1).toString(16).toUpperCase().padStart(8, "0");
    return "DEV-" + h1.slice(0, 4) + h2.slice(0, 4);
  }

  async function getDeviceId() {
    const computed = computeTraitsHash();
    try {
      localStorage.setItem("sonic_device_id", computed);
    } catch (e) {}
    return computed;
  }

  function getDeviceLabel() {
    const ua = (global.navigator && global.navigator.userAgent) || "Browser";
    if (/Android/i.test(ua)) return "Android Smartphone";
    if (/iPhone|iPad/i.test(ua)) return "Apple iOS Device";
    if (/Windows/i.test(ua)) return "Windows PC Browser";
    if (/Mac/i.test(ua)) return "Mac Browser";
    return "Registered Browser Device";
  }

  async function initGoogleButton(containerId, onCredential, onUnavailable) {
    const container = document.getElementById(containerId);
    if (!container) return;
    try {
      const res = await fetch("/api/auth/config");
      const cfg = await res.json();
      if (!cfg.google_enabled || !cfg.google_client_id) {
        if (onUnavailable) {
          onUnavailable("Email / Gmail + Password login is active. (Optional: set GOOGLE_CLIENT_ID to also show 1-click Google OAuth popup on localhost/HTTPS.)");
        }
        return;
      }
      const isSecureOrigin = global.location && (
        global.location.protocol === "https:" ||
        global.location.hostname === "localhost" ||
        global.location.hostname === "127.0.0.1"
      );
      if (!isSecureOrigin) {
        if (onUnavailable) {
          onUnavailable("Google 1-click popup requires HTTPS or localhost; use your bound Email / Gmail + Password on Wi-Fi HTTP.");
        }
        return;
      }
      const renderGsi = () => {
        if (!global.google || !global.google.accounts || !global.google.accounts.id) return;
        global.google.accounts.id.initialize({
          client_id: cfg.google_client_id,
          callback: (resp) => {
            if (resp && resp.credential && onCredential) {
              onCredential(resp.credential);
            }
          }
        });
        container.innerHTML = "";
        global.google.accounts.id.renderButton(container, {
          theme: "filled_black",
          size: "large",
          width: container.offsetWidth || 320,
          text: "continue_with",
          shape: "pill"
        });
      };
      if (global.google && global.google.accounts && global.google.accounts.id) {
        renderGsi();
      } else {
        const s = document.createElement("script");
        s.src = "https://accounts.google.com/gsi/client";
        s.async = true;
        s.defer = true;
        s.onload = renderGsi;
        document.head.appendChild(s);
      }
    } catch (e) {
      if (onUnavailable) onUnavailable("Google Sign-In unavailable offline.");
    }
  }

  global.SonicDevice = {
    getDeviceId,
    getDeviceLabel,
    initGoogleButton
  };
})(window);
