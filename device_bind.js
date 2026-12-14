/* SonicAttend Shared Device Fingerprinting & Google Sign-In Helper */
(function (global) {
  "use strict";

  const DEVICE_STORAGE_KEY = "sonic_device_id";
  const IDB_NAME = "SonicAttendDB";
  const IDB_STORE = "device";
  const DEVICE_ID_RE = /^DEV-[A-F0-9]{12}$/;

  function generateRandomDeviceId() {
    const bytes = new Uint8Array(6);
    if (global.crypto && typeof global.crypto.getRandomValues === "function") {
      global.crypto.getRandomValues(bytes);
    } else {
      for (let i = 0; i < bytes.length; i++) {
        bytes[i] = Math.floor(Math.random() * 256);
      }
    }
    let hex = "";
    for (let i = 0; i < bytes.length; i++) {
      hex += bytes[i].toString(16).padStart(2, "0").toUpperCase();
    }
    return "DEV-" + hex;
  }

  function idbReadDeviceId() {
    return new Promise((resolve) => {
      if (!global.indexedDB) return resolve(null);
      try {
        const req = global.indexedDB.open(IDB_NAME, 1);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(IDB_STORE)) {
            db.createObjectStore(IDB_STORE);
          }
        };
        req.onsuccess = () => {
          try {
            const db = req.result;
            const tx = db.transaction(IDB_STORE, "readonly");
            const getReq = tx.objectStore(IDB_STORE).get(DEVICE_STORAGE_KEY);
            getReq.onsuccess = () => resolve(getReq.result || null);
            getReq.onerror = () => resolve(null);
          } catch (e) {
            resolve(null);
          }
        };
        req.onerror = () => resolve(null);
      } catch (e) {
        resolve(null);
      }
    });
  }

  function idbWriteDeviceId(id) {
    return new Promise((resolve) => {
      if (!global.indexedDB) return resolve();
      try {
        const req = global.indexedDB.open(IDB_NAME, 1);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(IDB_STORE)) {
            db.createObjectStore(IDB_STORE);
          }
        };
        req.onsuccess = () => {
          try {
            const db = req.result;
            const tx = db.transaction(IDB_STORE, "readwrite");
            tx.objectStore(IDB_STORE).put(id, DEVICE_STORAGE_KEY);
            tx.oncomplete = () => resolve();
            tx.onerror = () => resolve();
          } catch (e) {
            resolve();
          }
        };
        req.onerror = () => resolve();
      } catch (e) {
        resolve();
      }
    });
  }

  async function getDeviceId() {
    let existing = null;
    try {
      const ls = global.localStorage.getItem(DEVICE_STORAGE_KEY);
      if (ls && DEVICE_ID_RE.test(ls)) existing = ls;
    } catch (e) {}

    if (!existing) {
      const idbVal = await idbReadDeviceId();
      if (idbVal && DEVICE_ID_RE.test(idbVal)) existing = idbVal;
    }

    const finalId = existing || generateRandomDeviceId();
    try {
      global.localStorage.setItem(DEVICE_STORAGE_KEY, finalId);
    } catch (e) {}
    await idbWriteDeviceId(finalId);
    return finalId;
  }

  function b64urlToBuf(b64url) {
    const pad = "=".repeat((4 - (b64url.length % 4)) % 4);
    const b64 = (b64url + pad).replace(/-/g, "+").replace(/_/g, "/");
    const bin = global.atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes.buffer;
  }

  function bufToB64url(buf) {
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i]);
    return global.btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
  }

  async function isBiometricSupported() {
    if (!global.isSecureContext || !global.PublicKeyCredential) return false;
    try {
      if (typeof global.PublicKeyCredential.getClientCapabilities === "function") {
        const caps = await global.PublicKeyCredential.getClientCapabilities();
        if (caps && typeof caps.passkeyPlatformAuthenticator === "boolean") {
          return caps.passkeyPlatformAuthenticator;
        }
      }
      if (typeof global.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable === "function") {
        return await global.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable();
      }
      return true;
    } catch (e) {
      return false;
    }
  }

  function serializeAttestation(cred) {
    if (typeof cred.toJSON === "function") return cred.toJSON();
    const resp = cred.response;
    return {
      id: cred.id,
      rawId: bufToB64url(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bufToB64url(resp.clientDataJSON),
        attestationObject: bufToB64url(resp.attestationObject),
        transports: typeof resp.getTransports === "function" ? resp.getTransports() : ["internal"]
      }
    };
  }

  function serializeAssertion(cred) {
    if (typeof cred.toJSON === "function") return cred.toJSON();
    const resp = cred.response;
    return {
      id: cred.id,
      rawId: bufToB64url(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bufToB64url(resp.clientDataJSON),
        authenticatorData: bufToB64url(resp.authenticatorData),
        signature: bufToB64url(resp.signature),
        userHandle: resp.userHandle ? bufToB64url(resp.userHandle) : null
      }
    };
  }

  async function enrollBiometric() {
    const supported = await isBiometricSupported();
    if (!supported) {
      return { ok: false, unsupported: true, error: "Phone fingerprint/biometric requires HTTPS and a device with screen lock/fingerprint." };
    }
    const optRes = await fetch("/api/webauthn/register/options", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin"
    });
    const optionsJSON = await optRes.json();
    if (!optRes.ok) {
      return { ok: false, error: optionsJSON.error || "Could not start fingerprint setup." };
    }

    const publicKey = typeof global.PublicKeyCredential.parseCreationOptionsFromJSON === "function"
      ? global.PublicKeyCredential.parseCreationOptionsFromJSON(optionsJSON)
      : {
          ...optionsJSON,
          challenge: b64urlToBuf(optionsJSON.challenge),
          user: { ...optionsJSON.user, id: b64urlToBuf(optionsJSON.user.id) },
          excludeCredentials: (optionsJSON.excludeCredentials || []).map((c) => ({ ...c, id: b64urlToBuf(c.id) }))
        };

    let cred;
    try {
      cred = await global.navigator.credentials.create({ publicKey });
    } catch (err) {
      if (err.name === "InvalidStateError") {
        return { ok: false, error: "Fingerprint passkey is already registered on this device." };
      }
      if (err.name === "NotAllowedError" || err.name === "AbortError") {
        return { ok: false, cancelled: true, error: "Fingerprint prompt was cancelled or timed out." };
      }
      return { ok: false, error: err.message || "Biometric registration failed." };
    }

    const encodedResponse = serializeAttestation(cred);
    const rpId = (optionsJSON.rp && optionsJSON.rp.id) || (publicKey.rp && publicKey.rp.id);
    try {
      const verifyRes = await fetch("/api/webauthn/register/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(encodedResponse)
      });
      const verifyData = await verifyRes.json();
      if (!verifyRes.ok) {
        if (global.PublicKeyCredential.signalUnknownCredential && rpId) {
          await global.PublicKeyCredential.signalUnknownCredential({ rpId, credentialId: encodedResponse.id }).catch(() => {});
        }
        return { ok: false, error: verifyData.error || "Server rejected biometric credential." };
      }
      return { ok: true, ...verifyData };
    } catch (serverErr) {
      if (global.PublicKeyCredential.signalUnknownCredential && rpId) {
        await global.PublicKeyCredential.signalUnknownCredential({ rpId, credentialId: encodedResponse.id }).catch(() => {});
      }
      return { ok: false, error: "Network error while saving fingerprint." };
    }
  }

  let _authAbort = null;

  async function verifyBiometric() {
    const supported = await isBiometricSupported();
    if (!supported) {
      return { ok: false, unsupported: true, error: "Biometric verification requires HTTPS and a fingerprint-capable device." };
    }
    if (_authAbort) _authAbort.abort();
    _authAbort = new AbortController();

    const optRes = await fetch("/api/webauthn/auth/options", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin"
    });
    const optionsJSON = await optRes.json();
    if (!optRes.ok) {
      return { ok: false, error_code: optionsJSON.error_code, error: optionsJSON.error || "Could not start fingerprint verification." };
    }

    const publicKey = typeof global.PublicKeyCredential.parseRequestOptionsFromJSON === "function"
      ? global.PublicKeyCredential.parseRequestOptionsFromJSON(optionsJSON)
      : {
          ...optionsJSON,
          challenge: b64urlToBuf(optionsJSON.challenge),
          allowCredentials: (optionsJSON.allowCredentials || []).map((c) => ({ ...c, id: b64urlToBuf(c.id) }))
        };

    let cred;
    try {
      cred = await global.navigator.credentials.get({ publicKey, signal: _authAbort.signal });
    } catch (err) {
      if (err.name === "NotAllowedError" || err.name === "AbortError") {
        return { ok: false, cancelled: true, error: "Fingerprint verification cancelled." };
      }
      return { ok: false, error: err.message || "Fingerprint verification failed." };
    }

    const encodedCredential = serializeAssertion(cred);
    const rpId = optionsJSON.rpId || publicKey.rpId;
    const verifyRes = await fetch("/api/webauthn/auth/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(encodedCredential)
    });
    const verifyData = await verifyRes.json();
    if (!verifyRes.ok) {
      if (verifyRes.status === 404 && global.PublicKeyCredential.signalUnknownCredential && rpId) {
        await global.PublicKeyCredential.signalUnknownCredential({ rpId, credentialId: encodedCredential.id }).catch(() => {});
      }
      return { ok: false, error: verifyData.error || "Fingerprint did not match." };
    }
    return { ok: true, ...verifyData };
  }

  async function loginWithBiometric(identifier) {
    const supported = await isBiometricSupported();
    if (!supported) {
      return { ok: false, unsupported: true, error: "Fingerprint login requires HTTPS (or localhost) and device biometrics." };
    }
    if (_authAbort) _authAbort.abort();
    _authAbort = new AbortController();

    const deviceId = await getDeviceId();
    const optRes = await fetch("/api/webauthn/login/options", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ identifier: (identifier || "").trim(), device_id: deviceId })
    });
    const optionsJSON = await optRes.json();
    if (!optRes.ok) {
      return {
        ok: false,
        error_code: optionsJSON.error_code,
        usn: optionsJSON.usn,
        bound_device_id: optionsJSON.bound_device_id,
        current_device_id: optionsJSON.current_device_id,
        error: optionsJSON.error || "Could not start fingerprint login."
      };
    }

    const publicKey = typeof global.PublicKeyCredential.parseRequestOptionsFromJSON === "function"
      ? global.PublicKeyCredential.parseRequestOptionsFromJSON(optionsJSON)
      : {
          ...optionsJSON,
          challenge: b64urlToBuf(optionsJSON.challenge),
          allowCredentials: (optionsJSON.allowCredentials || []).map((c) => ({ ...c, id: b64urlToBuf(c.id) }))
        };

    let cred;
    try {
      cred = await global.navigator.credentials.get({ publicKey, signal: _authAbort.signal });
    } catch (err) {
      if (err.name === "NotAllowedError" || err.name === "AbortError") {
        return { ok: false, cancelled: true, error: "Fingerprint prompt cancelled." };
      }
      return { ok: false, error: err.message || "Fingerprint login failed." };
    }

    const encodedCredential = serializeAssertion(cred);
    encodedCredential.device_id = deviceId;
    const rpId = optionsJSON.rpId || publicKey.rpId;
    const verifyRes = await fetch("/api/webauthn/login/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(encodedCredential)
    });
    const verifyData = await verifyRes.json();
    if (!verifyRes.ok) {
      if (verifyRes.status === 404 && global.PublicKeyCredential.signalUnknownCredential && rpId) {
        await global.PublicKeyCredential.signalUnknownCredential({ rpId, credentialId: encodedCredential.id }).catch(() => {});
      }
      return {
        ok: false,
        error_code: verifyData.error_code,
        usn: verifyData.usn,
        bound_device_id: verifyData.bound_device_id,
        current_device_id: verifyData.current_device_id,
        error: verifyData.error || "Fingerprint login failed."
      };
    }
    return { ok: true, ...verifyData };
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
    initGoogleButton,
    isBiometricSupported,
    enrollBiometric,
    verifyBiometric,
    loginWithBiometric
  };
})(window);
