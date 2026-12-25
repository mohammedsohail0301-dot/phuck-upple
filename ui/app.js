const screenPairing = document.getElementById("screen-pairing");
const screenDashboard = document.getElementById("screen-dashboard");
const lockOverlay = document.getElementById("lock-overlay");
const handshakeOverlay = document.getElementById("handshake-overlay");
const handshakeTitle = document.getElementById("handshake-title");
const handshakeSubtitle = document.getElementById("handshake-subtitle");

const machineStatePill = document.getElementById("machine-state-pill");
const usbFallbackBanner = document.getElementById("usb-fallback-banner");
const externalAdbBanner = document.getElementById("external-adb-banner");
const panelUsb = document.getElementById("panel-usb");
const panelWireless = document.getElementById("panel-wireless");
const usbDot = document.getElementById("usb-dot");
const usbDeviceTitle = document.getElementById("usb-device-title");
const usbDeviceSub = document.getElementById("usb-device-sub");
const btnConnectUsb = document.getElementById("btn-connect-usb");
const usbErrorAlert = document.getElementById("usb-error-alert");

const pairingLiveStatus = document.getElementById("pairing-live-status");
const wirelessListTitle = document.getElementById("wireless-list-title");
const discoveredList = document.getElementById("discovered-list");
const dashWifiAdbBanner = document.getElementById("dash-wifi-adb-banner");
const dashMdnsStatus = document.getElementById("dash-mdns-status");

const wirelessAdbModal = document.getElementById("wireless-adb-modal");
const pinVerifyModal = document.getElementById("pin-verify-modal");
const pinCountdownPill = document.getElementById("pin-countdown-pill");
const pinPeerLabel = document.getElementById("pin-peer-label");
const pinCodeDisplay = document.getElementById("pin-code-display");
const pinModalError = document.getElementById("pin-modal-error");
const adbTabQr = document.getElementById("adb-tab-qr");
const adbTabPin = document.getElementById("adb-tab-pin");
const adbPanelQr = document.getElementById("adb-panel-qr");
const adbPanelPin = document.getElementById("adb-panel-pin");
const adbQrImage = document.getElementById("adb-qr-image");
const adbQrLoading = document.getElementById("adb-qr-loading");
const adbQrStatus = document.getElementById("adb-qr-status");
const adbDiscoverStatus = document.getElementById("adb-discover-status");
const adbIpInput = document.getElementById("adb-ip-input");
const adbPairPortInput = document.getElementById("adb-pair-port-input");
const adbIpLockBadge = document.getElementById("adb-ip-lock-badge");
const adbPortLockBadge = document.getElementById("adb-port-lock-badge");
const adbCodeInput = document.getElementById("adb-code-input");
const adbConnectPortInput = document.getElementById("adb-connect-port-input");
const adbAdvancedFallback = document.getElementById("adb-advanced-fallback");
const adbManualIpInput = document.getElementById("adb-manual-ip-input");
const adbManualPairPortInput = document.getElementById("adb-manual-pair-port-input");
const adbModalAlert = document.getElementById("adb-modal-alert");
const btnSubmitAdbPair = document.getElementById("btn-submit-adb-pair");
const btnRetryAdbConnect = document.getElementById("btn-retry-adb-connect");
const btnRegenAdbQr = document.getElementById("btn-regen-adb-qr");
let qrScanLocked = false;

const dashModeBadge = document.getElementById("dash-mode-badge");
const dashPeerName = document.getElementById("dash-peer-name");
const dashSerialLabel = document.getElementById("dash-serial-label");
const eventCounter = document.getElementById("event-counter");
const lockBadge = document.getElementById("lock-badge");
const toggleMirrorScreen = document.getElementById("toggle-mirror-screen");
const eventFeed = document.getElementById("event-feed");
const toastEl = document.getElementById("toast");

const usbDebugPill1 = document.getElementById("usb-debug-pill-1");
const usbDebugPill2 = document.getElementById("usb-debug-pill-2");
const trackpadHookPill = document.getElementById("trackpad-hook-pill");
const permAxBadge = document.getElementById("perm-ax-badge");
const btnRecheckAx = document.getElementById("btn-recheck-ax");
const btnOpenAxSettings = document.getElementById("btn-open-ax-settings");
const btnOpenLanSettings = document.getElementById("btn-open-lan-settings");
const btnOpenFwSettings = document.getElementById("btn-open-fw-settings");

let toastTimer = null;
let lastScrcpyExitShown = "";
let pendingAutoMirror = false;
let prefsLockUntil = 0;
let lastStatusPeerIp = "";
let lastEventsSignature = "__init__";
let lastLiveStatusSeq = 0;
let qrPollTimer = null;
let mdnsPollTimer = null;
let lastToastKind = "info";
let cachedWifiPeers = [];
let wasOnDashboard = false;
let lastTransferSuccessSeq = 0;
let lastTransferErrorSeq = 0;

function clearWifiDeviceCache(message = "Searching for devices on the same Wi-Fi that have the LinkBridge app...") {
  cachedWifiPeers = [];
  lastStatusPeerIp = "";
  discoveredList.innerHTML = `
    <div class="scanning-state">
      <span class="pulse-dot"></span>
      <span>${escapeHtml(message)}</span>
    </div>`;
}

function stopMdnsAutoDiscovery() {
  if (mdnsPollTimer) {
    clearInterval(mdnsPollTimer);
    mdnsPollTimer = null;
  }
}

function startMdnsAutoDiscovery() {
  stopMdnsAutoDiscovery();
  adbAdvancedFallback.classList.add("hidden");
  adbAdvancedFallback.open = false;
  adbIpInput.value = "";
  adbPairPortInput.value = "";
  adbConnectPortInput.value = "";
  adbIpInput.readOnly = true;
  adbPairPortInput.readOnly = true;
  adbIpLockBadge.textContent = "Auto";
  adbPortLockBadge.textContent = "Auto";
  adbDiscoverStatus.textContent = "Searching automatically via mDNS for Wireless Debugging…";

  const startedAt = Date.now();
  let inFlight = false;
  let focusedOnce = false;
  let lastSeenEndpoint = "";

  const tick = async () => {
    if (inFlight) return;
    inFlight = true;
    try {
      const res = await window.pywebview.api.discover_wireless_adb(lastStatusPeerIp || "");
      if (!res) return;

      if (res.already_connected) {
        stopMdnsAutoDiscovery();
        adbDiscoverStatus.textContent = `Connected: ${res.serial}`;
        showToast(`Connected! (${res.serial})`, "ok");
        closeWirelessAdbModal();
        if (res.status) renderStatus(res.status);
        return;
      }

      if (res.suggested_ip && res.suggested_pair_port) {
        const ep = `${res.suggested_ip}:${res.suggested_pair_port}`;
        const changed = lastSeenEndpoint && lastSeenEndpoint !== ep;
        lastSeenEndpoint = ep;

        // Continuously keep locked IP/Port refreshed WITHOUT clearing typed 6-digit code!
        adbIpInput.value = res.suggested_ip;
        adbPairPortInput.value = res.suggested_pair_port;
        adbIpInput.readOnly = true;
        adbPairPortInput.readOnly = true;
        adbIpLockBadge.textContent = "Locked";
        adbPortLockBadge.textContent = "Locked";
        adbAdvancedFallback.classList.add("hidden");
        adbDiscoverStatus.textContent = changed
          ? `Pairing port updated live (${res.suggested_pair_port}) — enter your 6-digit code.`
          : "Auto-detected & locked (live refresh ON) — enter only the 6-digit code.";
        if (!focusedOnce) {
          focusedOnce = true;
          adbCodeInput.focus();
        }
        return;
      }

      if (!lastSeenEndpoint && Date.now() - startedAt >= 10000) {
        adbDiscoverStatus.textContent = "mDNS hasn't seen the pairing dialog yet — still watching, or use Advanced below.";
        adbAdvancedFallback.classList.remove("hidden");
        if (lastStatusPeerIp && lastStatusPeerIp !== "127.0.0.1" && !adbManualIpInput.value) {
          adbManualIpInput.value = lastStatusPeerIp;
        }
      }
    } catch (_) {
    } finally {
      inFlight = false;
    }
  };

  tick();
  // Keep polling every 1.6s until pairing succeeds or modal closes
  mdnsPollTimer = setInterval(tick, 1600);
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function stopQrPolling() {
  if (qrPollTimer) {
    clearInterval(qrPollTimer);
    qrPollTimer = null;
  }
}

async function runMdnsAutoFill(silent = false) {
  if (!silent) adbDiscoverStatus.textContent = "Scanning adb mdns services…";
  try {
    const res = await window.pywebview.api.discover_wireless_adb(adbIpInput.value.trim());
    if (res && res.suggested_ip) adbIpInput.value = res.suggested_ip;
    if (res && res.suggested_pair_port) adbPairPortInput.value = res.suggested_pair_port;
    if (res && res.suggested_connect_port) adbConnectPortInput.value = res.suggested_connect_port;

    if (res && res.already_connected) {
      adbDiscoverStatus.textContent = `Connected: ${res.serial}`;
      showToast(`Wireless ADB connected (${res.serial})`, "ok");
      closeWirelessAdbModal();
      if (res.status) renderStatus(res.status);
      return;
    }

    if (res && res.ok && (res.suggested_pair_port || res.suggested_connect_port)) {
      adbDiscoverStatus.textContent = "Auto-filled from mDNS — enter the 6-digit pairing code.";
    } else if (!silent) {
      adbDiscoverStatus.textContent = (res && res.error) || "No mDNS target found — enter IP, ports & 6-digit code.";
    }
  } catch (_) {}
}

async function startQrPairingFlow() {
  if (qrScanLocked) return;
  stopQrPolling();
  stopMdnsAutoDiscovery();
  adbModalAlert.classList.add("hidden");
  adbQrImage.classList.add("hidden");
  adbQrLoading.classList.remove("hidden");
  adbQrLoading.textContent = "Generating…";
  adbQrStatus.className = "adb-qr-status";
  adbQrStatus.textContent = "Listening for phone...";
  btnRetryAdbConnect.classList.add("hidden");
  if (btnRegenAdbQr) btnRegenAdbQr.disabled = false;

  const res = await window.pywebview.api.start_wireless_adb_qr_pairing(lastStatusPeerIp);
  if (!res || !res.ok || !res.qr_data_url) {
    adbQrLoading.textContent = "QR unavailable";
    adbQrStatus.className = "adb-qr-status error";
    adbQrStatus.textContent = (res && res.error) || "Use 6-Digit Code tab instead.";
    return;
  }

  adbQrImage.src = res.qr_data_url;
  adbQrImage.classList.remove("hidden");
  adbQrLoading.classList.add("hidden");
  adbQrStatus.textContent = res.message || "Listening for phone...";

  qrPollTimer = setInterval(async () => {
    try {
      const q = await window.pywebview.api.get_wireless_adb_qr_status();
      if (!q) return;
      if (q.message) adbQrStatus.textContent = q.message;
      // Only show red error once all bounded retries fail (active === false); keep calm status during refresh.
      const isError = q.state === "error" || (q.state === "connect_refused" && !q.active);
      const isWarn = q.state === "timeout" || q.state === "paired_only" || q.state === "waiting_connect_port" || (q.state === "connect_refused" && q.active);
      adbQrStatus.className = "adb-qr-status" + (isError ? " error" : isWarn ? " warn" : "");
      const isScanInProgress = q.state === "pairing" || q.state === "waiting_connect_port" || q.state === "connecting";
      qrScanLocked = isScanInProgress;
      if (btnRegenAdbQr) btnRegenAdbQr.disabled = isScanInProgress;
      const showRetry = !q.active && (q.state === "waiting_connect_port" || q.state === "connect_refused" || q.state === "paired_only");
      btnRetryAdbConnect.classList.toggle("hidden", !showRetry);
      if ((q.state === "connect_refused" || q.state === "waiting_connect_port") && !q.active) {
        qrScanLocked = false;
        if (btnRegenAdbQr) btnRegenAdbQr.disabled = false;
        stopQrPolling();
      }
      if (q.state === "connected") {
        qrScanLocked = false;
        if (btnRegenAdbQr) btnRegenAdbQr.disabled = false;
        stopQrPolling();
        btnRetryAdbConnect.classList.add("hidden");
        showToast("Connected!", "ok");
        closeWirelessAdbModal();
        if (q.status) renderStatus(q.status);
      }
      // Keep reconciling in background even after timeout/paired_only so late connections
      // clear any pending error and jump straight to "Connected!" (stops on modal close).
    } catch (_) {}
  }, 800);
}

function setAdbModalTab(tab) {
  const isQr = tab === "qr";
  const hasVisibleQr = !adbQrImage.classList.contains("hidden") && Boolean(adbQrImage.src);
  const alreadyQr = isQr && adbTabQr.classList.contains("active") && !adbPanelQr.classList.contains("hidden") && (Boolean(qrPollTimer) || qrScanLocked || hasVisibleQr);
  adbTabQr.classList.toggle("active", isQr);
  adbTabPin.classList.toggle("active", !isQr);
  adbPanelQr.classList.toggle("hidden", !isQr);
  adbPanelPin.classList.toggle("hidden", isQr);
  adbModalAlert.classList.add("hidden");

  if (isQr) {
    stopMdnsAutoDiscovery();
    // Never regenerate <service_name>/<password> mid-scan if QR tab is already active
    if (!alreadyQr) startQrPairingFlow();
  } else {
    stopQrPolling();
    window.pywebview.api.cancel_wireless_adb_qr_pairing().catch(() => {});
    startMdnsAutoDiscovery();
  }
}

function openWirelessAdbModal(autoMirror = false) {
  pendingAutoMirror = autoMirror;
  qrScanLocked = false;
  if (btnRegenAdbQr) btnRegenAdbQr.disabled = false;
  adbModalAlert.classList.add("hidden");
  adbModalAlert.textContent = "";
  btnRetryAdbConnect.classList.add("hidden");
  wirelessAdbModal.classList.remove("hidden");
  // #1 Default: QR Code pairing (zero typing); switching to 6-Digit Code auto-fills & locks IP/port via mDNS
  setAdbModalTab("qr");
  if (window.pywebview && window.pywebview.api && window.pywebview.api.notify_android_adb_guide) {
    window.pywebview.api.notify_android_adb_guide().catch(() => {});
  }
}

function renderPinChallenge(pinState, mstate) {
  const show = Boolean(pinState && pinState.active && mstate !== "DASHBOARD" && mstate !== "CONNECTION_CONFIRMED" && mstate !== "HANDSHAKING");
  pinVerifyModal.classList.toggle("hidden", !show);
  if (!show) return;
  const raw = String(pinState.pin || "000000");
  pinCodeDisplay.textContent = raw.length === 6 ? `${raw.slice(0, 3)} ${raw.slice(3)}` : raw;
  pinCountdownPill.textContent = `${Number(pinState.expires_in || 0)}s`;
  pinPeerLabel.textContent = `Enter this 6-digit PIN on ${pinState.peer_name || "your phone"} to unlock the session.`;
  if (pinState.error) {
    pinModalError.textContent = pinState.error;
    pinModalError.classList.remove("hidden");
  } else {
    pinModalError.classList.add("hidden");
  }
}

function closeWirelessAdbModal() {
  stopQrPolling();
  stopMdnsAutoDiscovery();
  qrScanLocked = false;
  if (btnRegenAdbQr) btnRegenAdbQr.disabled = false;
  pendingAutoMirror = false;
  wirelessAdbModal.classList.add("hidden");
  if (window.pywebview && window.pywebview.api) {
    window.pywebview.api.cancel_wireless_adb_qr_pairing().catch(() => {});
  }
}

function showToast(msg, kind = "info") {
  lastToastKind = kind;
  toastEl.textContent = msg;
  toastEl.classList.remove("warn", "error");
  if (kind === "warn") toastEl.classList.add("warn");
  else if (kind === "error") toastEl.classList.add("error");
  toastEl.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastEl.classList.remove("show"), kind === "error" ? 4500 : 3200);
}

toastEl.addEventListener("click", async () => {
  if (lastToastKind !== "error") return;
  toastEl.classList.remove("show");
  const st = await window.pywebview.api.get_status();
  if (st && st.machine_state !== "DASHBOARD") {
    if (st.mode === "usb") {
      const res = await window.pywebview.api.run_usb_preflight();
      if (res && res.status) renderStatus(res.status);
    } else {
      await window.pywebview.api.scan_network_companions();
    }
  }
});

function setActiveModeTab(mode) {
  document.querySelectorAll("[data-mode]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === mode);
  });
}

function renderPeers(peers, mode) {
  wirelessListTitle.textContent = "Devices on same Wi-Fi";
  cachedWifiPeers = Array.isArray(peers) ? peers : [];

  if (!cachedWifiPeers.length) {
    discoveredList.innerHTML = `
      <div class="scanning-state">
        <span class="pulse-dot"></span>
        <span>Searching for devices on the same Wi-Fi that have the LinkBridge app...</span>
      </div>`;
    return;
  }

  discoveredList.innerHTML = cachedWifiPeers
    .map((p) => {
      const isReady = p.ready !== false;
      const subText = isReady
        ? `${escapeHtml(p.ip)} &bull; Ready to connect`
        : `${escapeHtml(p.ip)} &bull; Setup needed on phone/tablet — follow the guide in the app`;
      const badgeClass = isReady ? "pill pill-green" : "pill";
      const badgeText = isReady ? escapeHtml((p.mode || mode).toUpperCase()) : "Setup needed";
      return `
      <button class="peer-card${isReady ? "" : " peer-card-disabled"}" type="button" data-device-id="${escapeHtml(p.device_id)}" data-ready="${isReady ? "1" : "0"}" ${isReady ? "" : "disabled"}>
        <div style="text-align: left;">
          <div class="peer-name">${escapeHtml(p.device_name || "Android Phone")}</div>
          <div class="meta-label">${subText}</div>
        </div>
        <span class="${badgeClass}">${badgeText}</span>
      </button>`;
    })
    .join("");

  discoveredList.querySelectorAll(".peer-card").forEach((card) => {
    if (card.dataset.ready !== "1") return;
    card.addEventListener("click", async () => {
      const did = card.dataset.deviceId;
      showToast("Generating 6-digit verification PIN...", "info");
      const res = await window.pywebview.api.initiate_pin_pairing(did, mode);
      if (res && !res.ok) {
        showToast(res.error || "Connection failed — click to retry", "error");
      }
      if (res && res.status) renderStatus(res.status);
      else {
        const st = await window.pywebview.api.get_status();
        renderStatus(st);
      }
    });
  });
}

function renderStatus(status) {
  if (!status) return;
  document.body.classList.toggle("lite-hud", Boolean(status.lite_hud));

  const mstate = status.machine_state || "DISCOVERING";
  machineStatePill.textContent = mstate;
  setActiveModeTab(status.mode || "usb");
  if (status.peer_ip && status.peer_ip !== "127.0.0.1") {
    lastStatusPeerIp = status.peer_ip;
  }

  // Live step-by-step connectivity status pop-ups & inline Screen 1 line
  if (status.live_status) {
    pairingLiveStatus.textContent = status.live_status;
    pairingLiveStatus.className = "live-status-line" + (status.live_status_kind ? ` ${status.live_status_kind}` : "");
    const seq = Number(status.live_status_seq || 0);
    if (seq > lastLiveStatusSeq) {
      lastLiveStatusSeq = seq;
      showToast(status.live_status, status.live_status_kind || "info");
    }
  }

  // Sync persisted preference toggles & segmented tabs without clobbering mid-click
  if (Date.now() > prefsLockUntil) {
    const syncCheck = (id, val) => {
      const el = document.getElementById(id);
      if (el && typeof val === "boolean") el.checked = val;
    };
    syncCheck("pref-notif-sync", status.notification_sync_enabled);
    syncCheck("pref-call-notifs", status.call_notifications_enabled);
    syncCheck("pref-ring-chime", status.mac_ring_chime_enabled);
    syncCheck("pref-smooth-media", status.smooth_media);
    syncCheck("pref-lite-hud", status.lite_hud);
    syncCheck("pref-screen-sleep", status.screen_sleep_active);

    if (status.media_output) {
      document.querySelectorAll("[data-media]").forEach((b) => {
        b.classList.toggle("active", b.dataset.media === status.media_output);
      });
    }
    if (status.audio_codec) {
      document.querySelectorAll("[data-codec]").forEach((b) => {
        b.classList.toggle("active", b.dataset.codec === status.audio_codec);
      });
    }
  }

  const usbDetected = Boolean(status.usb_detected);
  usbDebugPill1.classList.toggle("hidden", !usbDetected);
  usbDebugPill1.classList.toggle("pill-green", usbDetected);
  usbDebugPill2.classList.toggle("hidden", !usbDetected);

  if (status.trackpad_hook_active) {
    trackpadHookPill.classList.remove("hidden");
    trackpadHookPill.classList.add("pill-green");
    trackpadHookPill.textContent = "Trackpad Swipe: Active";
  } else if (status.accessibility_needed) {
    trackpadHookPill.classList.remove("hidden", "pill-green");
    trackpadHookPill.textContent = "Enable Accessibility";
  } else {
    trackpadHookPill.classList.add("hidden");
  }

  if (permAxBadge) {
    const axNeeded = Boolean(status.accessibility_needed);
    permAxBadge.textContent = axNeeded ? "Accessibility: Needed" : "Accessibility: Ready";
    permAxBadge.classList.toggle("pill-green", !axNeeded);
  }

  // Mandatory 6-Digit PIN modal (synced from Mac or Android initiated challenge)
  renderPinChallenge(status.pin_challenge, mstate);

  // Handshake Confirmation Overlay
  if (mstate === "CONNECTION_CONFIRMED" || mstate === "HANDSHAKING") {
    handshakeOverlay.classList.remove("hidden");
    handshakeTitle.textContent = "Connection Made \u2014 Shaking Hands\u2026";
    handshakeSubtitle.textContent =
      mstate === "CONNECTION_CONFIRMED"
        ? `Peer ${status.peer_name || "Android Phone"} verified`
        : "Exchanging local session token over link";
  } else {
    handshakeOverlay.classList.add("hidden");
  }

  // Surface unexpected scrcpy exit without auto-relaunching
  if (status.scrcpy_last_exit && status.scrcpy_last_exit.code !== null && status.scrcpy_last_exit.code !== 0) {
    const sig = `${status.scrcpy_last_exit.code}:${status.scrcpy_last_exit.error || ""}`;
    if (sig !== lastScrcpyExitShown) {
      lastScrcpyExitShown = sig;
      showToast(`Mirror exited (code ${status.scrcpy_last_exit.code})${status.scrcpy_last_exit.error ? ": " + status.scrcpy_last_exit.error : ""}`);
    }
  }

  if (mstate === "DASHBOARD" && status.connected && status.paired) {
    wasOnDashboard = true;
    screenPairing.classList.remove("active");
    screenDashboard.classList.add("active");

    dashModeBadge.textContent = (status.mode || "usb").toUpperCase();
    dashPeerName.textContent = status.peer_name || status.device_model || "Android Phone";
    dashSerialLabel.textContent = status.serial || status.peer_ip || "--";
    eventCounter.textContent = String((status.events || []).length);

    const locked = Boolean(status.screen_state && status.screen_state.locked);
    lockOverlay.classList.toggle("hidden", !locked);
    lockBadge.textContent = locked ? "Locked" : "Unlocked";
    toggleMirrorScreen.checked = Boolean(status.scrcpy_running);

    const adbInfo = status.wifi_adb_status || {};
    const needDashAdb = status.mode === "wifi" && !adbInfo.ready;
    dashWifiAdbBanner.classList.toggle("hidden", !needDashAdb);
    if (dashMdnsStatus && needDashAdb) {
      dashMdnsStatus.textContent = status.mdns_discovery_label || "Discovering IP & port...";
    }

    renderEvents(status.events || []);
  } else {
    if (wasOnDashboard) {
      // Immediately stop any pairing/discovery pollers and clear cached Wi-Fi list after End Session / disconnect.
      wasOnDashboard = false;
      stopQrPolling();
      stopMdnsAutoDiscovery();
      btnRetryAdbConnect.classList.add("hidden");
      wirelessAdbModal.classList.add("hidden");
      clearWifiDeviceCache();
    }
    dashWifiAdbBanner.classList.add("hidden");
    screenDashboard.classList.remove("active");
    screenPairing.classList.add("active");
    lockOverlay.classList.add("hidden");

    if (status.usb_fallback_notice) {
      usbFallbackBanner.textContent = status.usb_fallback_notice;
      usbFallbackBanner.classList.remove("hidden");
    } else {
      usbFallbackBanner.classList.add("hidden");
    }
    if (externalAdbBanner) {
      externalAdbBanner.classList.toggle("hidden", !Boolean(status.external_adb_reattached));
    }

    if (status.mode === "usb") {
      panelUsb.classList.remove("hidden");
      panelWireless.classList.add("hidden");

      // Requirement 3: Green Flag ONLY when LinkBridge Android app is actively open on Screen 1
      const usbGreenFlag = Boolean(status.usb_companion_ready);
      usbDot.classList.toggle("online", usbGreenFlag);
      if (usbGreenFlag) {
        usbDeviceTitle.textContent = status.device_model || "Android Phone (USB)";
        usbDeviceSub.textContent = "LinkBridge open on phone — ready to connect instantly";
        btnConnectUsb.disabled = false;
      } else if (usbDetected || status.usb_tunnel_active) {
        usbDeviceTitle.textContent = status.device_model || "USB cable detected";
        usbDeviceSub.textContent = "Open LinkBridge on your phone (Screen 1) to enable Connect";
        btnConnectUsb.disabled = true;
      } else {
        usbDeviceTitle.textContent = "No USB device detected";
        usbDeviceSub.textContent = "Plug in with USB debugging enabled or switch to Wi-Fi";
        btnConnectUsb.disabled = true;
      }

      if (status.last_error) {
        usbErrorAlert.textContent = status.last_error;
        usbErrorAlert.classList.remove("hidden");
      } else {
        usbErrorAlert.classList.add("hidden");
      }
    } else {
      panelUsb.classList.add("hidden");
      panelWireless.classList.remove("hidden");
      renderPeers(status.peers || [], status.mode);
    }
  }
}

function formatEventTime(ev) {
  const tsMs = Number(ev.timestamp_ms);
  if (Number.isFinite(tsMs) && tsMs > 0) {
    const diffSec = Math.floor((Date.now() - tsMs) / 1000);
    if (diffSec < 45) return "now";
    const d = new Date(tsMs);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }
  const raw = String(ev.timestamp || "");
  if (raw.length >= 19 && raw.includes("T")) return raw.slice(11, 16);
  return "now";
}

function renderEvents(events) {
  const list = Array.isArray(events) ? events.slice(0, 40) : [];
  const sig = list.length
    ? list.map((ev) => `${ev.id || ""}:${ev.timestamp_ms || ev.timestamp || ""}:${ev.title || ""}:${ev.body || ""}`).join("|")
    : "__empty__";

  // Skip DOM teardown/re-creation when unchanged to prevent hover resets & flicker
  if (sig === lastEventsSignature) return;
  lastEventsSignature = sig;

  if (!list.length) {
    eventFeed.innerHTML =
      '<p class="empty-feed">Waiting for notifications, calls, and SMS from your phone&hellip;</p>';
    return;
  }

  eventFeed.innerHTML = list
    .map((ev) => {
      const appLabel = ev.app_name || ev.source || (ev.event_type === "call" ? "Incoming Call" : "Android");
      const timeLabel = formatEventTime(ev);
      const titleText = ev.title || appLabel;
      const bodyText = ev.body || "";
      return `
      <div class="event-item" data-id="${escapeHtml(ev.id)}">
        <div class="event-meta">
          <span class="event-app">${escapeHtml(appLabel)}</span>
          <span>&middot;</span>
          <span class="mono">${escapeHtml(timeLabel)}</span>
        </div>
        <div class="event-title">${escapeHtml(titleText)}</div>
        ${bodyText ? `<div class="event-body">${escapeHtml(bodyText)}</div>` : ""}
      </div>`;
    })
    .join("");
}

// Single delegated click listener on the scrollable feed (never re-bound per poll)
eventFeed.addEventListener("click", async (e) => {
  const item = e.target.closest(".event-item");
  if (!item || !eventFeed.contains(item)) return;
  const res = await window.pywebview.api.open_mirror_from_notification(item.dataset.id);
  if (res && !res.ok) {
    if (res.wifi_adb_needed) openWirelessAdbModal(true);
    showToast(res.error || "Mirror unavailable");
  } else if (res && res.locked) {
    showToast(res.lock_warning || "Unlock phone to mirror.");
  }
});

// Mode tabs
document.querySelectorAll("[data-mode]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    usbErrorAlert.classList.add("hidden");
    clearWifiDeviceCache();
    const res = await window.pywebview.api.select_mode(btn.dataset.mode);
    if (res && res.status) renderStatus(res.status);
  });
});

// USB Re-check & Manual Connect (never auto-enters dashboard)
document.getElementById("btn-recheck-usb").addEventListener("click", async () => {
  const res = await window.pywebview.api.run_usb_preflight();
  if (res && res.status) renderStatus(res.status);
});

btnConnectUsb.addEventListener("click", async () => {
  usbErrorAlert.classList.add("hidden");
  btnConnectUsb.disabled = true;
  const res = await window.pywebview.api.connect_usb_direct();
  if (res && res.status) renderStatus(res.status);
  if (!res || !res.ok) {
    usbErrorAlert.textContent = (res && res.error) || "USB handshake failed";
    usbErrorAlert.classList.remove("hidden");
    btnConnectUsb.disabled = false;
  }
});

// Scan Wi-Fi
document.getElementById("btn-scan-network").addEventListener("click", async () => {
  clearWifiDeviceCache("Refreshing local network…");
  await window.pywebview.api.scan_network_companions();
  const st = await window.pywebview.api.get_status();
  renderStatus(st);
});

// Inline Pair Wireless ADB modal wiring (Screen 2 only)
document.getElementById("btn-cancel-pin").addEventListener("click", async () => {
  const res = await window.pywebview.api.cancel_pin_pairing();
  pinVerifyModal.classList.add("hidden");
  if (res && res.status) renderStatus(res.status);
});
document.getElementById("btn-open-adb-pair-2").addEventListener("click", () => openWirelessAdbModal(false));
document.getElementById("btn-close-adb-modal").addEventListener("click", closeWirelessAdbModal);
adbTabQr.addEventListener("click", () => setAdbModalTab("qr"));
adbTabPin.addEventListener("click", () => setAdbModalTab("pin"));
document.getElementById("btn-regen-adb-qr").addEventListener("click", startQrPairingFlow);

btnRetryAdbConnect.addEventListener("click", async () => {
  btnRetryAdbConnect.disabled = true;
  adbModalAlert.classList.add("hidden");
  adbQrStatus.className = "adb-qr-status";
  adbQrStatus.textContent = "Refreshing mDNS connect port...";
  try {
    const res = await window.pywebview.api.retry_wireless_adb_connect(lastStatusPeerIp || "");
    if (res && res.ok) {
      btnRetryAdbConnect.classList.add("hidden");
      showToast(`Connected! (${res.serial})`, "ok");
      closeWirelessAdbModal();
      if (res.status) renderStatus(res.status);
      return;
    }
    const msg = (res && (res.message || res.error)) || "Paired — waiting for connect port";
    adbQrStatus.textContent = msg;
    adbQrStatus.className = "adb-qr-status " + (res && res.phase === "connect_refused" ? "error" : "warn");
    adbModalAlert.textContent = msg;
    adbModalAlert.classList.remove("hidden");
    btnRetryAdbConnect.classList.remove("hidden");
  } finally {
    btnRetryAdbConnect.disabled = false;
  }
});

btnSubmitAdbPair.addEventListener("click", async () => {
  adbModalAlert.classList.add("hidden");
  const ip = adbIpInput.value.trim() || adbManualIpInput.value.trim();
  const pairPort = adbPairPortInput.value.trim() || adbManualPairPortInput.value.trim();
  const code = adbCodeInput.value.trim();
  const connectPort = adbConnectPortInput.value.trim();
  if (!ip || !pairPort) {
    adbAdvancedFallback.classList.remove("hidden");
    adbAdvancedFallback.open = true;
    adbModalAlert.textContent = "Waiting for mDNS auto-discovery — or enter IP and Pairing Port in Advanced below.";
    adbModalAlert.classList.remove("hidden");
    return;
  }
  btnSubmitAdbPair.disabled = true;
  const res = await window.pywebview.api.pair_and_connect_wireless_adb(
    ip,
    pairPort,
    code,
    connectPort
  );
  btnSubmitAdbPair.disabled = false;
  if (!res || !res.ok) {
    if (res && res.paired_only) {
      adbAdvancedFallback.classList.remove("hidden");
      adbAdvancedFallback.open = true;
      btnRetryAdbConnect.classList.remove("hidden");
      const phaseMsg = res.message || res.error || "Paired — waiting for connect port";
      adbQrStatus.textContent = phaseMsg;
      adbQrStatus.className = "adb-qr-status " + (res.phase === "connect_refused" ? "error" : "warn");
      adbModalAlert.textContent = phaseMsg;
      adbModalAlert.classList.remove("hidden");
      return;
    }
    adbModalAlert.textContent = (res && res.error) || "Wireless ADB pairing failed";
    adbModalAlert.classList.remove("hidden");
    return;
  }
  showToast(`Connected! (${res.serial})`, "ok");
  adbCodeInput.value = "";
  closeWirelessAdbModal();
  if (res.status) renderStatus(res.status);
});

// Dashboard Controls (scrcpy only starts/stops from explicit user action)
toggleMirrorScreen.addEventListener("change", async () => {
  const res = await window.pywebview.api.toggle_scrcpy();
  if (res && !res.ok) {
    toggleMirrorScreen.checked = false;
    if (res.wifi_adb_needed) {
      openWirelessAdbModal(true);
    }
    showToast(res.error || "Mirror could not start");
  }
});

// 2.5D Card Tilt & Specular Glow (skip scrollable .feed-card to prevent WKWebView diagonal tearing)
document.querySelectorAll(".dash-card:not(.feed-card)").forEach((card) => {
  card.addEventListener("mousemove", (e) => {
    if (document.body.classList.contains("lite-hud")) return;
    const rect = card.getBoundingClientRect();
    const nx = (e.clientX - rect.left) / rect.width;
    const ny = (e.clientY - rect.top) / rect.height;
    card.style.setProperty("--mx", `${nx * 100}%`);
    card.style.setProperty("--my", `${ny * 100}%`);
    const rx = (0.5 - ny) * 4;
    const ry = (nx - 0.5) * 4;
    card.style.transform = `rotateX(${rx.toFixed(2)}deg) rotateY(${ry.toFixed(2)}deg) translateY(-2px)`;
  });
  card.addEventListener("mouseleave", () => {
    card.style.transform = "";
  });
});

document.getElementById("btn-wake-screen").addEventListener("click", async () => {
  await window.pywebview.api.wake_screen();
});

document.getElementById("btn-end-session").addEventListener("click", async () => {
  stopQrPolling();
  stopMdnsAutoDiscovery();
  btnRetryAdbConnect.classList.add("hidden");
  wirelessAdbModal.classList.add("hidden");
  clearWifiDeviceCache();
  const res = await window.pywebview.api.end_session();
  if (res && res.status) renderStatus(res.status);
});

document.getElementById("btn-clear-events").addEventListener("click", async () => {
  await window.pywebview.api.clear_events();
  const st = await window.pywebview.api.get_status();
  renderStatus(st);
});

document.querySelectorAll("[data-media]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    prefsLockUntil = Date.now() + 1500;
    document.querySelectorAll("[data-media]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    await window.pywebview.api.set_media_output(btn.dataset.media);
  });
});

document.querySelectorAll("[data-codec]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    prefsLockUntil = Date.now() + 1500;
    document.querySelectorAll("[data-codec]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    await window.pywebview.api.set_preferences({ audio_codec: btn.dataset.codec });
  });
});

const prefMap = {
  "pref-smooth-media": "smooth_media",
  "pref-lite-hud": "lite_hud",
  "pref-notif-sync": "notification_sync_enabled",
  "pref-call-notifs": "call_notifications_enabled",
  "pref-ring-chime": "mac_ring_chime_enabled",
};
Object.entries(prefMap).forEach(([id, key]) => {
  document.getElementById(id).addEventListener("change", async (e) => {
    prefsLockUntil = Date.now() + 1500;
    await window.pywebview.api.set_preferences({ [key]: e.target.checked });
  });
});

document.getElementById("pref-screen-sleep").addEventListener("change", async (e) => {
  prefsLockUntil = Date.now() + 1500;
  await window.pywebview.api.set_screen_sleep(e.target.checked);
});

document.querySelectorAll(".gesture-btn").forEach((btn) => {
  btn.addEventListener("click", async () => {
    await window.pywebview.api.gesture(btn.dataset.gesture, null);
  });
});

// Instant AirDrop-Style Drag & Drop to Phone Downloads
const fullDropOverlay = document.getElementById("full-drop-overlay");
const transferStatus = document.getElementById("transfer-status");
let dragDepth = 0;

window.hideDropOverlay = function () {
  dragDepth = 0;
  fullDropOverlay.classList.add("hidden");
};

window.addEventListener("dragenter", (e) => {
  e.preventDefault();
  dragDepth++;
  fullDropOverlay.classList.remove("hidden");
});

window.addEventListener("dragover", (e) => {
  e.preventDefault();
});

window.addEventListener("dragleave", (e) => {
  e.preventDefault();
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) fullDropOverlay.classList.add("hidden");
});

window.addEventListener("drop", (e) => {
  e.preventDefault();
  window.hideDropOverlay();
});

window.addEventListener("dragend", () => window.hideDropOverlay());
window.addEventListener("blur", () => window.hideDropOverlay());

document.getElementById("btn-choose-files").addEventListener("click", async () => {
  const res = await window.pywebview.api.choose_and_push_files();
  if (res && !res.ok && !res.cancelled) {
    showToast(res.error || "File push failed");
  }
});

// Guided macOS Permissions & Network Tips
if (trackpadHookPill) {
  trackpadHookPill.addEventListener("click", () => {
    if (trackpadHookPill.textContent.includes("Enable")) {
      window.pywebview.api.open_macos_settings("accessibility").catch(() => {});
    }
  });
}
if (btnOpenAxSettings) {
  btnOpenAxSettings.addEventListener("click", () => {
    window.pywebview.api.open_macos_settings("accessibility").catch(() => {});
  });
}
if (btnOpenLanSettings) {
  btnOpenLanSettings.addEventListener("click", () => {
    window.pywebview.api.open_macos_settings("local_network").catch(() => {});
  });
}
if (btnOpenFwSettings) {
  btnOpenFwSettings.addEventListener("click", () => {
    window.pywebview.api.open_macos_settings("firewall").catch(() => {});
  });
}
if (btnRecheckAx) {
  btnRecheckAx.addEventListener("click", async () => {
    const res = await window.pywebview.api.recheck_accessibility();
    if (res && res.status) renderStatus(res.status);
    showToast(
      res && res.trusted ? "Accessibility permission active" : "Accessibility still disabled in System Settings",
      res && res.trusted ? "ok" : "warn"
    );
  });
}

// Zero-ADB launch: fetch initial passive status only (USB ADB runs ONLY when user selects USB tab).
window.addEventListener("pywebviewready", async () => {
  try {
    const st = await window.pywebview.api.get_status();
    if (st) renderStatus(st);
  } catch (_) {}
});

// 500ms transfer status poll (fires a single toast per completed/failed Mac -> Android push)
setInterval(async () => {
  if (!screenDashboard.classList.contains("active")) return;
  try {
    const tr = await window.pywebview.api.get_transfer_status();
    if (!tr) return;
    const sSeq = Number(tr.last_success_seq || 0);
    const eSeq = Number(tr.last_error_seq || 0);
    if (sSeq < lastTransferSuccessSeq) lastTransferSuccessSeq = sSeq;
    if (eSeq < lastTransferErrorSeq) lastTransferErrorSeq = eSeq;

    if (tr.transfer_active) {
      transferStatus.textContent = `Sending ${tr.filename} (${tr.completed}/${tr.total}) to Phone Downloads...`;
    } else if (tr.last_error) {
      transferStatus.textContent = `Error: ${tr.last_error}`;
      if (eSeq > lastTransferErrorSeq) {
        lastTransferErrorSeq = eSeq;
        showToast(`Transfer failed: ${tr.last_error}`, "error");
      }
    } else if (tr.last_success) {
      transferStatus.textContent = `Sent ${tr.last_success} to Phone Downloads`;
      if (sSeq > lastTransferSuccessSeq) {
        lastTransferSuccessSeq = sSeq;
        const count = Number(tr.completed || tr.total || 1);
        const msg =
          count > 1
            ? `${count} files sent to Android! (${tr.last_success})`
            : `File sent to Android! (${tr.last_success})`;
        showToast(msg, "ok");
      }
    } else {
      transferStatus.textContent = "Drag & drop any file anywhere on this window to send instantly.";
    }
  } catch (_) {}
}, 500);

// Status poll (fast during handshake, 1200ms otherwise)
setInterval(async () => {
  try {
    const st = await window.pywebview.api.get_status();
    renderStatus(st);
  } catch (_) {}
}, 900);
