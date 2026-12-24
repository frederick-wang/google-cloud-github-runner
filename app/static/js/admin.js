(function () {
    "use strict";

    var root = document.documentElement;
    var body = document.body;
    var tooltipEl = document.getElementById("ui-tooltip");

    var catalog = { languages: [], strings: {} };
    var catalogScript = document.getElementById("i18n-catalog");
    if (catalogScript && catalogScript.textContent) {
        try {
            catalog = JSON.parse(catalogScript.textContent);
        } catch (e) {
            catalog = { languages: [], strings: {} };
        }
    }

    var langMetaMap = {};
    (catalog.languages || []).forEach(function (item) {
        langMetaMap[item.code] = item;
    });

    var OUTCOME_CLASSES = {
        created: "state-standby",
        completed: "state-active",
        failover: "state-cooldown",
        failed: "state-error",
    };

    var VM_STATUS_CLASSES = {
        running: "state-active",
        provisioning: "state-standby",
        staging: "state-standby",
        stopping: "state-paused",
        terminated: "state-paused",
        stopped: "state-paused",
        suspending: "state-paused",
        suspended: "state-paused",
        repairing: "state-cooldown",
    };

    var PROJECT_ID_RE = /^[a-z][a-z0-9-]{4,28}[a-z0-9]$/;
    var ZONE_RE = /^[a-z]+-[a-z]+\d+-[a-f]$/;
    var GITHUB_JOB_URL_RE = /^https:\/\/github\.com\/(?!\.{1,2}\/)[A-Za-z0-9_.-]+\/(?!\.{1,2}\/)[A-Za-z0-9_.-]+\/(?:actions\/runs\/[0-9]+(?:\/job\/[0-9]+)?|runs\/[0-9]+)$/;

    var initialLang = root.getAttribute("data-lang") || "en";
    if (!langMetaMap[initialLang]) initialLang = "en";

    var state = {
        lang: initialLang,
        autoRefresh: true,
        dirty: false,
        lastSyncMs: Date.now(),
        refreshInFlight: false,
        refreshController: null,
        submitting: false,
        tipTarget: null,
        tipTimer: null,
        tipLastHideMs: 0,
        suppressFocusTipUntil: 0,
        lastPreflightData: null,
    };

    function normalizeLangTag(raw) {
        if (!raw) return "";
        var cleaned = String(raw).trim().toLowerCase().replace(/_/g, "-");
        if (langMetaMap[cleaned]) return cleaned;
        var primary = cleaned.split("-")[0];
        return langMetaMap[primary] ? primary : "";
    }

    function getCookie(name) {
        var match = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
        return match ? decodeURIComponent(match[1]) : "";
    }

    function setCookie(name, value) {
        document.cookie = name + "=" + encodeURIComponent(value) + "; path=/admin; max-age=31536000; SameSite=Lax";
    }

    function parseVars(el) {
        if (!el) return null;
        var raw = el.getAttribute("data-vars");
        if (!raw) return null;
        try {
            return JSON.parse(raw);
        } catch (e) {
            return null;
        }
    }

    function t(key, vars) {
        var entry = catalog.strings && catalog.strings[key];
        var text = (entry && (entry[state.lang] || entry.en)) || key;
        if (vars && typeof vars === "object") {
            Object.keys(vars).forEach(function (k) {
                text = text.split("{" + k + "}").join(String(vars[k]));
            });
        }
        return text;
    }

    function setNodeVars(el, vars) {
        if (!el) return;
        if (vars && Object.keys(vars).length > 0) {
            el.setAttribute("data-vars", JSON.stringify(vars));
        } else {
            el.removeAttribute("data-vars");
        }
    }

    function syncFieldSelectLabels() {
        document.querySelectorAll('.ui-select[data-select-kind="field"]').forEach(function (sel) {
            var activeOpt = sel.querySelector('.ui-select-option[aria-selected="true"]');
            var valSpan = sel.querySelector(".ui-select-value");
            if (!activeOpt || !valSpan) return;
            var optLabel = activeOpt.querySelector(".ui-select-option-label");
            var key = optLabel ? optLabel.getAttribute("data-i18n") : "";
            if (key) {
                valSpan.setAttribute("data-i18n", key);
                valSpan.textContent = t(key);
            } else if (optLabel) {
                valSpan.textContent = optLabel.textContent;
            }
        });
    }

    function syncLangSelectUI() {
        var langSelect = document.getElementById("lang-select");
        if (!langSelect) return;
        var meta = langMetaMap[state.lang] || { code: "en", label: "English", dir: "ltr" };
        var labelEl = document.getElementById("lang-select-label");
        if (labelEl) labelEl.textContent = meta.label;
        langSelect.querySelectorAll(".ui-select-option").forEach(function (opt) {
            opt.setAttribute("aria-selected", opt.getAttribute("data-value") === state.lang ? "true" : "false");
        });
    }

    function applyLanguage(lang) {
        if (!langMetaMap[lang]) lang = "en";
        var meta = langMetaMap[lang] || { code: "en", label: "English", dir: "ltr" };
        state.lang = meta.code;
        root.setAttribute("data-lang", state.lang);
        root.setAttribute("lang", state.lang);
        root.setAttribute("dir", meta.dir || "ltr");
        document.title = t("app.title");

        try {
            localStorage.setItem("admin_lang", state.lang);
        } catch (e) {
            // Ignore storage restrictions.
        }
        setCookie("admin_lang", state.lang);

        syncLangSelectUI();

        document.querySelectorAll("[data-i18n]").forEach(function (el) {
            var key = el.getAttribute("data-i18n");
            if (key) {
                el.textContent = t(key, parseVars(el));
            }
        });

        document.querySelectorAll("[data-ph]").forEach(function (el) {
            var key = el.getAttribute("data-ph");
            if (key) {
                el.setAttribute("placeholder", t(key, parseVars(el)));
            }
        });

        document.querySelectorAll("[data-label-key]").forEach(function (el) {
            var key = el.getAttribute("data-label-key");
            if (key) {
                el.setAttribute("data-label", t(key));
            }
        });

        document.querySelectorAll("[data-aria-label]").forEach(function (el) {
            var key = el.getAttribute("data-aria-label");
            if (key) {
                el.setAttribute("aria-label", t(key));
            }
        });

        syncFieldSelectLabels();
        updateSyncAgeLabel();
        if (typeof updateOnboardingSnippets === "function") {
            updateOnboardingSnippets();
        }
        if (state.lastPreflightData && typeof renderPreflightResults === "function") {
            renderPreflightResults(state.lastPreflightData);
        }
        if (state.tipTarget && tooltipEl && !tooltipEl.hidden) {
            showTooltip(state.tipTarget, true);
        }
    }

    // --- Custom fixed-position multi-line top-layer tooltip portal ---

    function findTipOwner(node) {
        if (!node || node.nodeType !== 1) return null;
        return node.closest("[data-tip], [data-tip-raw]");
    }

    function resolveTipText(target) {
        if (!target) return "";
        var key = target.getAttribute("data-tip");
        if (key) {
            return t(key, parseVars(target)).replace(/\\n/g, "\n");
        }
        var raw = target.getAttribute("data-tip-raw") || "";
        return raw.replace(/\\n/g, "\n");
    }

    function positionTooltip(target) {
        if (!tooltipEl || !target) return;
        var rect = target.getBoundingClientRect();
        var margin = 8;
        var gap = 8;

        tooltipEl.style.left = "0px";
        tooltipEl.style.top = "0px";
        var tipRect = tooltipEl.getBoundingClientRect();

        var left = rect.left + (rect.width - tipRect.width) / 2;
        left = Math.max(margin, Math.min(left, window.innerWidth - tipRect.width - margin));

        var top = rect.top - tipRect.height - gap;
        var placement = "top";
        if (top < margin) {
            top = rect.bottom + gap;
            placement = "bottom";
        }
        if (top + tipRect.height > window.innerHeight - margin) {
            top = Math.max(margin, window.innerHeight - tipRect.height - margin);
        }

        tooltipEl.setAttribute("data-placement", placement);
        tooltipEl.style.left = Math.round(left) + "px";
        tooltipEl.style.top = Math.round(top) + "px";
    }

    function hideTooltip() {
        clearTimeout(state.tipTimer);
        if (state.tipTarget && state.tipTarget.getAttribute("aria-describedby") === "ui-tooltip") {
            state.tipTarget.removeAttribute("aria-describedby");
        }
        state.tipTarget = null;
        if (!tooltipEl) return;
        tooltipEl.classList.remove("is-visible");
        if (typeof tooltipEl.hidePopover === "function") {
            try {
                tooltipEl.hidePopover();
            } catch (e) {
                // Ignore if already closed.
            }
        }
        if (!tooltipEl.hidden) {
            state.tipLastHideMs = Date.now();
            tooltipEl.hidden = true;
        }
    }

    function showTooltip(target, immediate) {
        if (!tooltipEl || !target) return;
        if (document.querySelector(".ui-select.is-open")) return;
        var text = resolveTipText(target);
        if (!text) return;

        clearTimeout(state.tipTimer);
        var warm = Date.now() - state.tipLastHideMs < 300;
        var delay = immediate || warm ? 0 : 120;

        state.tipTimer = setTimeout(function () {
            if (!target.isConnected) return;
            if (document.querySelector(".ui-select.is-open")) return;
            if (state.tipTarget && state.tipTarget !== target && state.tipTarget.getAttribute("aria-describedby") === "ui-tooltip") {
                state.tipTarget.removeAttribute("aria-describedby");
            }
            state.tipTarget = target;
            target.setAttribute("aria-describedby", "ui-tooltip");
            tooltipEl.textContent = text;
            tooltipEl.hidden = false;
            if (typeof tooltipEl.showPopover === "function") {
                try {
                    tooltipEl.hidePopover();
                } catch (e) {
                    // Ignore when not currently open.
                }
                try {
                    tooltipEl.showPopover();
                } catch (e) {
                    // Fallback to normal fixed positioning.
                }
            } else {
                var host = target.closest("dialog[open]") || document.body;
                if (tooltipEl.parentNode !== host) {
                    host.appendChild(tooltipEl);
                }
            }
            positionTooltip(target);
            tooltipEl.classList.add("is-visible");
        }, delay);
    }

    if (tooltipEl) {
        document.addEventListener("pointerover", function (ev) {
            if (ev.pointerType === "touch") return;
            var owner = findTipOwner(ev.target);
            if (owner && owner !== state.tipTarget) {
                showTooltip(owner, false);
            }
        });
        document.addEventListener("pointerout", function (ev) {
            var owner = findTipOwner(ev.target);
            if (!owner) return;
            var nextOwner = findTipOwner(ev.relatedTarget);
            if (nextOwner !== owner) {
                hideTooltip();
            }
        });
        document.addEventListener("focusin", function (ev) {
            if (Date.now() < state.suppressFocusTipUntil) return;
            var owner = findTipOwner(ev.target);
            if (!owner) return;
            try {
                if (owner.matches && !owner.matches(":focus-visible")) return;
            } catch (e) {
                // Fallback for older browsers without :focus-visible support.
            }
            showTooltip(owner, true);
        });
        document.addEventListener("focusout", function () {
            hideTooltip();
        });
        document.addEventListener("click", function (ev) {
            var mark = ev.target.closest && ev.target.closest(".help-mark");
            if (!mark) return;
            ev.preventDefault();
            if (state.tipTarget === mark && !tooltipEl.hidden) {
                hideTooltip();
            } else {
                showTooltip(mark, true);
            }
        });
        document.addEventListener("keydown", function (ev) {
            if (ev.key === "Escape") {
                hideTooltip();
                return;
            }
            var mark = ev.target.closest && ev.target.closest(".help-mark");
            if (mark && (ev.key === "Enter" || ev.key === " ")) {
                ev.preventDefault();
                if (state.tipTarget === mark && !tooltipEl.hidden) {
                    hideTooltip();
                } else {
                    showTooltip(mark, true);
                }
            }
        });
        document.addEventListener("pointerdown", function (ev) {
            if (ev.target.closest && ev.target.closest(".help-mark")) return;
            hideTooltip();
        });
        window.addEventListener("scroll", hideTooltip, true);
        window.addEventListener("resize", hideTooltip);
    }

    // --- Custom Non-Native Select / Dropdown Controller ---

    function positionSelectMenu(selectEl) {
        var trigger = selectEl.querySelector(".ui-select-trigger");
        var menu = selectEl.querySelector(".ui-select-menu");
        if (!trigger || !menu) return;

        var rect = trigger.getBoundingClientRect();
        var margin = 8;
        var gap = 6;
        var isField = selectEl.classList.contains("ui-select-field");
        var isRtl = root.getAttribute("dir") === "rtl";

        menu.style.minWidth = Math.max(isField ? Math.round(rect.width) : 164, Math.round(rect.width)) + "px";
        if (isField) {
            menu.style.width = Math.round(rect.width) + "px";
        } else {
            menu.style.width = "";
        }

        menu.style.left = "0px";
        menu.style.top = "0px";
        var menuRect = menu.getBoundingClientRect();

        var left;
        if (isField) {
            left = rect.left;
        } else if (isRtl) {
            left = rect.left;
        } else {
            left = rect.right - menuRect.width;
        }
        left = Math.max(margin, Math.min(left, window.innerWidth - menuRect.width - margin));

        var top = rect.bottom + gap;
        if (top + menuRect.height > window.innerHeight - margin && rect.top - gap - menuRect.height >= margin) {
            top = rect.top - menuRect.height - gap;
        }
        top = Math.max(margin, Math.min(top, window.innerHeight - menuRect.height - margin));

        menu.style.left = Math.round(left) + "px";
        menu.style.top = Math.round(top) + "px";
    }

    function closeSelect(selectEl, restoreFocus) {
        if (!selectEl || !selectEl.classList.contains("is-open")) return;
        var trigger = selectEl.querySelector(".ui-select-trigger");
        var menu = selectEl.querySelector(".ui-select-menu");
        selectEl.classList.remove("is-open");
        if (trigger) trigger.setAttribute("aria-expanded", "false");
        if (menu) menu.hidden = true;
        if (restoreFocus && trigger) trigger.focus();
    }

    function closeAllSelects(restoreFocus) {
        document.querySelectorAll(".ui-select.is-open").forEach(function (sel) {
            closeSelect(sel, restoreFocus);
        });
    }

    function openSelect(selectEl) {
        if (!selectEl) return;
        var alreadyOpen = selectEl.classList.contains("is-open");
        closeAllSelects(false);
        hideTooltip();
        if (alreadyOpen) return;

        var trigger = selectEl.querySelector(".ui-select-trigger");
        var menu = selectEl.querySelector(".ui-select-menu");
        if (!trigger || !menu) return;

        selectEl.classList.add("is-open");
        trigger.setAttribute("aria-expanded", "true");
        menu.hidden = false;
        positionSelectMenu(selectEl);

        var selectedOpt = menu.querySelector('.ui-select-option[aria-selected="true"]') ||
            menu.querySelector(".ui-select-option");
        if (selectedOpt) selectedOpt.focus();
    }

    function selectOption(selectEl, optEl) {
        if (!selectEl || !optEl) return;
        var val = optEl.getAttribute("data-value") || "";
        var kind = selectEl.getAttribute("data-select-kind") || "field";

        selectEl.querySelectorAll(".ui-select-option").forEach(function (o) {
            o.setAttribute("aria-selected", o === optEl ? "true" : "false");
        });

        if (kind === "lang") {
            closeSelect(selectEl, true);
            applyLanguage(val);
            return;
        }

        var hiddenInput = selectEl.querySelector('input[type="hidden"]');
        if (hiddenInput) {
            hiddenInput.value = val;
            hiddenInput.dispatchEvent(new Event("change", { bubbles: true }));
        }
        syncFieldSelectLabels();
        closeSelect(selectEl, true);
    }

    document.addEventListener("click", function (ev) {
        var trigger = ev.target.closest(".ui-select-trigger");
        if (trigger) {
            ev.preventDefault();
            openSelect(trigger.closest(".ui-select"));
            return;
        }
        var opt = ev.target.closest(".ui-select-option");
        if (opt) {
            ev.preventDefault();
            selectOption(opt.closest(".ui-select"), opt);
            return;
        }
        if (!ev.target.closest(".ui-select")) {
            closeAllSelects(false);
        }
    });

    document.addEventListener("keydown", function (ev) {
        var trigger = ev.target.closest && ev.target.closest(".ui-select-trigger");
        if (trigger && (ev.key === "ArrowDown" || ev.key === "ArrowUp" || ev.key === "Enter" || ev.key === " ")) {
            var sel = trigger.closest(".ui-select");
            if (sel && !sel.classList.contains("is-open")) {
                ev.preventDefault();
                openSelect(sel);
            }
            return;
        }

        var openSel = document.querySelector(".ui-select.is-open");
        if (!openSel) return;

        var options = Array.prototype.slice.call(openSel.querySelectorAll(".ui-select-option"));
        if (options.length === 0) return;

        if (ev.key === "Escape") {
            ev.preventDefault();
            ev.stopPropagation();
            closeSelect(openSel, true);
            return;
        }
        if (ev.key === "Tab") {
            closeSelect(openSel, false);
            return;
        }

        var idx = options.indexOf(document.activeElement);
        if (ev.key === "ArrowDown") {
            ev.preventDefault();
            options[(idx + 1 + options.length) % options.length].focus();
        } else if (ev.key === "ArrowUp") {
            ev.preventDefault();
            options[(idx - 1 + options.length) % options.length].focus();
        } else if (ev.key === "Home") {
            ev.preventDefault();
            options[0].focus();
        } else if (ev.key === "End") {
            ev.preventDefault();
            options[options.length - 1].focus();
        } else if ((ev.key === "Enter" || ev.key === " ") && idx >= 0) {
            ev.preventDefault();
            selectOption(openSel, options[idx]);
        }
    }, true);

    window.addEventListener("resize", function () {
        document.querySelectorAll(".ui-select.is-open").forEach(positionSelectMenu);
    });
    window.addEventListener("scroll", function (ev) {
        if (ev.target && ev.target.closest && ev.target.closest(".ui-select-menu")) return;
        document.querySelectorAll(".ui-select.is-open").forEach(positionSelectMenu);
    }, true);

    // --- Initial language preference sync ---

    function syncInitialLang() {
        var qs = normalizeLangTag(new URLSearchParams(window.location.search).get("lang"));
        if (qs) {
            applyLanguage(qs);
            return;
        }
        var saved = normalizeLangTag(getCookie("admin_lang"));
        if (!saved) {
            try {
                saved = normalizeLangTag(localStorage.getItem("admin_lang"));
            } catch (e) {
                saved = "";
            }
        }
        if (saved && saved !== state.lang) {
            applyLanguage(saved);
        } else {
            syncLangSelectUI();
        }
    }

    // --- Copy buttons ---

    function copyText(text, btn) {
        function markCopied() {
            var origKey = btn.getAttribute("data-i18n");
            var origText = btn.textContent;
            btn.textContent = t("btn.copied");
            btn.classList.add("btn-active");
            setTimeout(function () {
                btn.classList.remove("btn-active");
                btn.textContent = origKey ? t(origKey, parseVars(btn)) : origText;
            }, 1500);
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(markCopied).catch(function () {
                fallbackCopy(text, markCopied);
            });
        } else {
            fallbackCopy(text, markCopied);
        }
    }

    function fallbackCopy(text, onDone) {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        try {
            document.execCommand("copy");
            onDone();
        } catch (e) {
            // Ignore clipboard errors in headless environments.
        }
        document.body.removeChild(ta);
    }

    document.addEventListener("click", function (ev) {
        var btn = ev.target.closest(".copy-btn");
        if (!btn) return;
        var direct = btn.getAttribute("data-copy-text");
        if (direct) {
            copyText(direct, btn);
            return;
        }
        var targetId = btn.getAttribute("data-copy-target");
        var codeEl = targetId ? document.getElementById(targetId) : null;
        if (codeEl) {
            copyText(codeEl.textContent || "", btn);
        }
    });

    // Exit early on login page (only language select & tooltips are needed).
    if (!body.classList.contains("admin-body")) {
        syncInitialLang();
        return;
    }

    var csrfToken = body.getAttribute("data-csrf") || "";
    var stateUrl = body.getAttribute("data-state-url") || "";
    var loginUrl = body.getAttribute("data-login-url") || "";
    var preflightUrl = body.getAttribute("data-preflight-url") || "";
    var manifestUrl = body.getAttribute("data-manifest-url") || "";
    var deleteUrl = body.getAttribute("data-delete-url") || "";
    var cpProject = body.getAttribute("data-cp-project") || "<control-plane-project>";
    var cpRegion = body.getAttribute("data-cp-region") || "asia-east2";
    var cpSa = body.getAttribute("data-cp-sa") || ("github-runners-manager@" + cpProject + ".iam.gserviceaccount.com");

    // --- Modal Dialog Controller ---

    function openDialog(dialog, opener, focusSelector) {
        if (!dialog) return;
        closeAllSelects(false);
        hideTooltip();
        dialog._opener = opener || document.activeElement;
        state.suppressFocusTipUntil = Date.now() + 120;
        if (typeof dialog.showModal === "function") {
            if (!dialog.open) dialog.showModal();
        } else {
            dialog.setAttribute("open", "");
        }
        if (focusSelector) {
            var target = dialog.querySelector(focusSelector);
            if (target) {
                try {
                    target.focus({ preventScroll: true });
                } catch (e) {
                    target.focus();
                }
            }
        }
    }

    function closeDialog(dialog) {
        if (!dialog) return;
        closeAllSelects(false);
        hideTooltip();
        if (typeof dialog.close === "function") {
            if (dialog.open) dialog.close();
        } else {
            dialog.removeAttribute("open");
        }
        if (dialog._opener && dialog._opener.isConnected && typeof dialog._opener.focus === "function") {
            dialog._opener.focus();
        }
    }

    function dialogHasUserInput(dialog) {
        if (!dialog || dialog.id === "confirm-dialog") return false;
        var inputs = dialog.querySelectorAll("input:not([type='hidden'])");
        for (var i = 0; i < inputs.length; i++) {
            var inp = inputs[i];
            if (inp.value !== inp.defaultValue) return true;
        }
        return false;
    }

    document.querySelectorAll("dialog.ui-dialog").forEach(function (dialog) {
        dialog.addEventListener("click", function (ev) {
            if (ev.target === dialog && !dialogHasUserInput(dialog)) {
                closeDialog(dialog);
            }
        });
        dialog.addEventListener("cancel", function (ev) {
            var openSel = dialog.querySelector(".ui-select.is-open");
            if (openSel) {
                ev.preventDefault();
                closeSelect(openSel, true);
                return;
            }
            hideTooltip();
        });
        dialog.addEventListener("close", function () {
            dialog.querySelectorAll(".ui-select.is-open").forEach(function (sel) {
                closeSelect(sel, false);
            });
            hideTooltip();
        });
    });

    document.addEventListener("click", function (ev) {
        var closeBtn = ev.target.closest("[data-dialog-close]");
        if (!closeBtn) return;
        var dialog = closeBtn.closest("dialog.ui-dialog");
        if (dialog) closeDialog(dialog);
    });

    // --- Modal Confirm Dialog (replaces browser-native window.confirm) ---

    var confirmDialog = document.getElementById("confirm-dialog");
    var confirmTitleEl = document.getElementById("confirm-dialog-title");
    var confirmMsgEl = document.getElementById("confirm-dialog-message");
    var confirmAcceptBtn = document.getElementById("confirm-accept-btn");
    var pendingConfirmAction = null;
    var confirmOpenedAt = 0;

    function askConfirm(titleKey, messageText, isDanger, opener, onConfirm) {
        if (!confirmDialog || !confirmMsgEl || !confirmAcceptBtn) {
            if (window.confirm(messageText)) onConfirm();
            return;
        }
        if (confirmTitleEl) {
            confirmTitleEl.setAttribute("data-i18n", titleKey);
            confirmTitleEl.textContent = t(titleKey);
        }
        confirmMsgEl.textContent = messageText;
        confirmAcceptBtn.classList.toggle("btn-danger", Boolean(isDanger));
        confirmAcceptBtn.classList.toggle("btn-primary", !isDanger);
        pendingConfirmAction = onConfirm;
        confirmOpenedAt = Date.now();
        // Focus Cancel by default on destructive confirmations so holding Enter cannot accidentally confirm.
        openDialog(confirmDialog, opener, isDanger ? "#confirm-cancel-btn" : "#confirm-accept-btn");
    }

    if (confirmAcceptBtn && confirmDialog) {
        confirmDialog.addEventListener("keydown", function (ev) {
            if (ev.repeat && (ev.key === "Enter" || ev.key === " ")) {
                ev.preventDefault();
            }
        });
        confirmAcceptBtn.addEventListener("click", function () {
            if (Date.now() - confirmOpenedAt < 180) return;
            var cb = pendingConfirmAction;
            pendingConfirmAction = null;
            closeDialog(confirmDialog);
            if (typeof cb === "function") cb();
        });
        confirmDialog.addEventListener("close", function () {
            pendingConfirmAction = null;
        });
    }

    document.addEventListener("submit", function (ev) {
        var form = ev.target;
        if (!form || form.id === "add-app-form") return;
        if (form._confirmBypassActive) {
            form._confirmBypassActive = false;
            return;
        }
        var btn = ev.submitter;
        if (!btn) return;

        var needsDirtyConfirm = state.dirty && btn.id !== "save-pools-btn";
        var confirmKey = btn.getAttribute("data-confirm");
        if (!needsDirtyConfirm && !confirmKey) return;

        ev.preventDefault();
        var parts = [];
        if (confirmKey) {
            parts.push(t(confirmKey, parseVars(btn)));
        }
        if (needsDirtyConfirm) {
            parts.push(t("dirty.confirm_body"));
        }
        var titleKey = confirmKey ? "dialog.confirm_title" : "dirty.confirm_title";
        var isDanger = btn.getAttribute("data-confirm-danger") === "1";

        askConfirm(titleKey, parts.join("\n\n"), isDanger, btn, function () {
            if (!form.isConnected) return;
            form._confirmBypassActive = true;
            try {
                if (typeof form.requestSubmit === "function") {
                    form.requestSubmit(btn);
                } else {
                    state.submitting = true;
                    form.submit();
                }
            } finally {
                form._confirmBypassActive = false;
            }
        });
    });

    // --- Dirty-form tracking for existing pools ---

    var poolsForm = document.getElementById("pools-edit-form");
    var dirtyBadge = document.getElementById("dirty-badge");
    var discardBtn = document.getElementById("discard-pools-btn");

    function recomputeDirty() {
        if (!poolsForm) return;
        var dirty = false;
        poolsForm.querySelectorAll(".pool-editable").forEach(function (input) {
            if (input.value !== (input.getAttribute("data-initial") || "")) {
                dirty = true;
            }
        });
        state.dirty = dirty;
        if (dirtyBadge) dirtyBadge.hidden = !dirty;
        if (discardBtn) discardBtn.hidden = !dirty;
    }

    if (poolsForm) {
        poolsForm.addEventListener("input", recomputeDirty);
        poolsForm.addEventListener("change", recomputeDirty);
    }

    if (discardBtn && poolsForm) {
        discardBtn.addEventListener("click", function () {
            poolsForm.querySelectorAll(".pool-editable").forEach(function (input) {
                input.value = input.getAttribute("data-initial") || "";
            });
            recomputeDirty();
        });
    }

    // --- Modal + Add Pool onboarding dialog & dynamic snippets ---

    var openAddPoolBtn = document.getElementById("open-add-pool-btn");
    var addPoolDialog = document.getElementById("add-pool-dialog");
    var newProjectInput = document.getElementById("new-project-input");
    var newZonesInput = document.getElementById("new-zones-input");
    var newTemplatesInput = document.getElementById("new-templates-input");
    var snippet1 = document.getElementById("snippet-step1");
    var snippet2 = document.getElementById("snippet-step2");
    var copyStep1Btn = document.getElementById("copy-step1-btn");
    var copyStep2Btn = document.getElementById("copy-step2-btn");
    var preflightBtn = document.getElementById("preflight-btn");
    var preflightBox = document.getElementById("preflight-results");

    function parseValidZones(zonesStr) {
        var items = (zonesStr || "").split(",").map(function (z) {
            return z.trim();
        }).filter(Boolean);
        if (items.length === 0) return null;
        var regions = {};
        for (var i = 0; i < items.length; i += 1) {
            if (!ZONE_RE.test(items[i])) return null;
            var r = items[i].split("-").slice(0, -1).join("-");
            regions[r] = true;
        }
        var keys = Object.keys(regions);
        if (keys.length !== 1) return null;
        return {
            region: keys[0],
            zoneSuffix: items[0].split("-").slice(-1)[0],
            zones: items,
        };
    }

    function updateOnboardingSnippets() {
        var rawProj = newProjectInput ? newProjectInput.value.trim() : "";
        var projValid = PROJECT_ID_RE.test(rawProj);
        var parsedZones = parseValidZones(newZonesInput ? newZonesInput.value : "");
        var valid = projValid && Boolean(parsedZones);

        var proj = projValid ? rawProj : "<worker-project-id>";
        var region = parsedZones ? parsedZones.region : cpRegion;
        var zoneSuffix = parsedZones ? parsedZones.zoneSuffix : "a";

        if (copyStep1Btn) copyStep1Btn.disabled = !valid;
        if (copyStep2Btn) copyStep2Btn.disabled = !valid;

        if (snippet1) {
            snippet1.textContent = [
                t("snippet.worker_comment"),
                "gcloud services enable compute.googleapis.com iam.googleapis.com \\",
                "  cloudresourcemanager.googleapis.com serviceusage.googleapis.com \\",
                "  --project='" + proj + "'",
                "WORKER_NUM=$(gcloud projects describe '" + proj + "' --format='value(projectNumber)')",
                "",
                t("snippet.cp_comment"),
                "for SA in \"service-${WORKER_NUM}@compute-system.iam.gserviceaccount.com\" \\",
                "          \"${WORKER_NUM}@cloudservices.gserviceaccount.com\" \\",
                "          '" + cpSa + "'; do",
                "  gcloud projects add-iam-policy-binding '" + cpProject + "' \\",
                "    --member=\"serviceAccount:${SA}\" --role=roles/compute.imageUser",
                "done",
            ].join("\n");
        }

        if (snippet2) {
            var varFile = projValid ? proj + ".tfvars" : "<worker-project-id>.tfvars";
            snippet2.textContent = [
                "cat <<'EOF' > 'gcp/worker/" + varFile + "'",
                'project_id                          = "' + proj + '"',
                'region                              = "' + region + '"',
                'zone                                = "' + zoneSuffix + '"',
                'control_plane_service_account_email = "' + cpSa + '"',
                'source_image_project_id             = "' + cpProject + '"',
                "github_runners_max_run_duration     = 7200",
                "EOF",
                'GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)" terraform -chdir=gcp/worker init',
                "terraform -chdir=gcp/worker workspace select -or-create '" + proj + "'",
                'GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)" terraform -chdir=gcp/worker apply -var-file=\'' + varFile + "'",
            ].join("\n");
        }
    }

    if (openAddPoolBtn && addPoolDialog) {
        openAddPoolBtn.addEventListener("click", function () {
            updateOnboardingSnippets();
            openDialog(addPoolDialog, openAddPoolBtn, "#new-key-input");
        });
    }

    if (newProjectInput) newProjectInput.addEventListener("input", updateOnboardingSnippets);
    if (newZonesInput) newZonesInput.addEventListener("input", updateOnboardingSnippets);
    updateOnboardingSnippets();

    function renderPreflightResults(data) {
        state.lastPreflightData = data;
        if (!preflightBox) return;
        preflightBox.textContent = "";

        if (data.error && (!data.checks || Object.keys(data.checks).length === 0)) {
            var errPill = document.createElement("span");
            errPill.className = "pill state-error";
            errPill.textContent = data.error;
            preflightBox.appendChild(errPill);
            return;
        }

        ["quotas", "templates", "zones"].forEach(function (k) {
            var item = data.checks && data.checks[k];
            if (!item) return;
            var pill = document.createElement("span");
            pill.className = "pill " + (item.ok ? "state-active" : "state-error");
            var label = t("preflight." + k);
            var statusWord = t(item.ok ? "preflight.pass" : "preflight.fail");
            pill.textContent = label + ": " + statusWord + " · " + (item.detail || "");
            preflightBox.appendChild(pill);
        });
    }

    if (preflightBtn && preflightUrl) {
        preflightBtn.addEventListener("click", function () {
            var proj = newProjectInput ? newProjectInput.value.trim() : "";
            var zones = newZonesInput ? newZonesInput.value.trim() : "";
            var templates = newTemplatesInput ? newTemplatesInput.value.trim() : "";
            preflightBtn.disabled = true;
            if (preflightBox) {
                preflightBox.textContent = t("preflight.testing");
            }
            fetch(preflightUrl, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrfToken,
                },
                body: JSON.stringify({ project_id: proj, zones: zones, allowed_templates: templates }),
            })
                .then(function (r) {
                    return r.json();
                })
                .then(renderPreflightResults)
                .catch(function (err) {
                    renderPreflightResults({ ok: false, error: String(err), checks: {} });
                })
                .finally(function () {
                    preflightBtn.disabled = false;
                });
        });
    }

    // --- Modal + Connect GitHub App dialog ---

    var openAddAppBtn = document.getElementById("open-add-app-btn");
    var addAppDialog = document.getElementById("add-app-dialog");
    var addAppForm = document.getElementById("add-app-form");
    var appTargetInput = document.getElementById("app-target-input");
    var appOrgField = document.getElementById("app-org-field");
    var appKeyInput = document.getElementById("app-key-input");
    var appOrgInput = document.getElementById("app-org-input");
    var appManifestBtn = document.getElementById("app-manifest-submit");
    var addAppError = document.getElementById("add-app-error");

    if (openAddAppBtn && addAppDialog) {
        openAddAppBtn.addEventListener("click", function () {
            if (addAppError) addAppError.textContent = "";
            openDialog(addAppDialog, openAddAppBtn, "#app-key-input");
        });
    }

    function syncAppTargetField() {
        if (!appTargetInput || !appOrgField) return;
        var isOrg = appTargetInput.value === "org";
        appOrgField.hidden = !isOrg;
        if (appOrgInput) {
            appOrgInput.required = isOrg;
            if (!isOrg) appOrgInput.value = "";
        }
    }

    if (appTargetInput && appOrgField) {
        appTargetInput.addEventListener("change", syncAppTargetField);
        syncAppTargetField();
    }

    var manifestAbortController = null;
    var manifestReqId = 0;

    if (addAppDialog) {
        addAppDialog.addEventListener("close", function () {
            manifestReqId += 1;
            if (manifestAbortController) {
                try {
                    manifestAbortController.abort();
                } catch (e) {
                    // Ignore abort errors.
                }
                manifestAbortController = null;
            }
            if (appManifestBtn) appManifestBtn.disabled = false;
        });
    }

    function submitManifestFlow() {
        if (addAppError) addAppError.textContent = "";
        if (appManifestBtn) appManifestBtn.disabled = true;

        manifestReqId += 1;
        var reqId = manifestReqId;
        if (manifestAbortController) {
            try {
                manifestAbortController.abort();
            } catch (e) {
                // Ignore abort errors.
            }
        }
        manifestAbortController = typeof AbortController === "function" ? new AbortController() : null;

        var targetType = appTargetInput ? appTargetInput.value : "org";
        var payload = {
            app_key: appKeyInput ? appKeyInput.value.trim() : "",
            target_type: targetType,
            org_name: targetType === "org" && appOrgInput ? appOrgInput.value.trim() : "",
        };
        var opts = {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRF-Token": csrfToken,
            },
            body: JSON.stringify(payload),
        };
        if (manifestAbortController) opts.signal = manifestAbortController.signal;

        fetch(manifestUrl, opts)
            .then(function (r) {
                return r.json().then(function (data) {
                    return { status: r.status, data: data };
                });
            })
            .then(function (res) {
                if (reqId !== manifestReqId || (addAppDialog && !addAppDialog.open)) return;
                if (res.status >= 400 || !res.data.github_action_url) {
                    if (addAppError) {
                        var pill = document.createElement("span");
                        pill.className = "pill state-error";
                        pill.textContent = (res.data && res.data.error) || t("manifest.err_failed");
                        addAppError.textContent = "";
                        addAppError.appendChild(pill);
                    }
                    if (appManifestBtn) appManifestBtn.disabled = false;
                    return;
                }
                state.dirty = false;
                var postForm = document.createElement("form");
                postForm.method = "post";
                postForm.action = res.data.github_action_url;
                var hidden = document.createElement("input");
                hidden.type = "hidden";
                hidden.name = "manifest";
                hidden.value = res.data.manifest;
                postForm.appendChild(hidden);
                document.body.appendChild(postForm);
                state.submitting = true;
                postForm.submit();
            })
            .catch(function (err) {
                if (reqId !== manifestReqId || (err && err.name === "AbortError")) return;
                if (addAppError) {
                    var pill = document.createElement("span");
                    pill.className = "pill state-error";
                    pill.textContent = String(err);
                    addAppError.textContent = "";
                    addAppError.appendChild(pill);
                }
                if (appManifestBtn) appManifestBtn.disabled = false;
            });
    }

    if (addAppForm && manifestUrl) {
        addAppForm.addEventListener("submit", function (ev) {
            ev.preventDefault();
            if (state.dirty) {
                askConfirm("dirty.confirm_title", t("dirty.confirm_body"), false, appManifestBtn, submitManifestFlow);
                return;
            }
            submitManifestFlow();
        });
    }

    // --- Smart 10s auto-refresh (pauses while editing, in dialogs/menus, or hidden) ---

    var autoToggleBtn = document.getElementById("auto-refresh-toggle");
    var manualRefreshBtn = document.getElementById("manual-refresh-btn");
    var syncAgeEl = document.getElementById("sync-age");

    function updateSyncAgeLabel() {
        if (!syncAgeEl) return;
        if (syncAgeEl.getAttribute("data-i18n") === "sync.sign_in_again") {
            syncAgeEl.textContent = t("sync.sign_in_again");
            return;
        }
        var secs = Math.max(0, Math.floor((Date.now() - state.lastSyncMs) / 1000));
        if (secs < 2) {
            syncAgeEl.textContent = t("sync.just_now");
        } else {
            syncAgeEl.textContent = t("sync.ago", { sec: secs });
        }
    }

    function pad2(n) {
        return n < 10 ? "0" + n : String(n);
    }

    function formatLocalTimestamp(isoStr) {
        if (!isoStr) return "—";
        var raw = String(isoStr).trim();
        if (!raw || raw === "—") return "—";
        var norm = raw.replace(" ", "T");
        if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(norm)) {
            norm += "Z";
        }
        var d = new Date(norm);
        if (isNaN(d.getTime())) {
            return raw.slice(0, 19).replace("T", " ");
        }
        return (
            d.getFullYear() +
            "-" +
            pad2(d.getMonth() + 1) +
            "-" +
            pad2(d.getDate()) +
            " " +
            pad2(d.getHours()) +
            ":" +
            pad2(d.getMinutes()) +
            ":" +
            pad2(d.getSeconds())
        );
    }

    function hydrateLocalTimestamps(scope) {
        (scope || document).querySelectorAll("[data-local-ts]").forEach(function (el) {
            var iso = el.getAttribute("data-local-ts");
            if (iso) {
                el.textContent = formatLocalTimestamp(iso);
            }
        });
    }

    function makeCell(text, labelKey, classes) {
        var td = document.createElement("td");
        if (classes) td.className = classes;
        td.setAttribute("data-label-key", labelKey);
        td.setAttribute("data-label", t(labelKey));
        var span = document.createElement("span");
        span.className = "ltr-token";
        span.textContent = text;
        td.appendChild(span);
        return td;
    }

    function sanitizeGithubJobUrl(url) {
        if (typeof url !== "string") return "";
        var trimmed = url.trim();
        return GITHUB_JOB_URL_RE.test(trimmed) ? trimmed : "";
    }

    function makeRepoCell(ev) {
        var td = document.createElement("td");
        td.className = "mono";
        td.setAttribute("data-label-key", "col.repo");
        td.setAttribute("data-label", t("col.repo"));
        var text = ev.repo || "—";
        var safeJobUrl = sanitizeGithubJobUrl(ev.job_url);
        if (safeJobUrl) {
            var link = document.createElement("a");
            link.className = "ltr-token";
            link.href = safeJobUrl;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = text;
            td.appendChild(link);
        } else {
            var span = document.createElement("span");
            span.className = "ltr-token";
            span.textContent = text;
            td.appendChild(span);
        }
        return td;
    }

    function makeTimeCell(isoStr, labelKey, classes) {
        var td = document.createElement("td");
        if (classes) td.className = classes;
        if (labelKey) {
            td.setAttribute("data-label-key", labelKey);
            td.setAttribute("data-label", t(labelKey));
        }
        var raw = isoStr ? String(isoStr).trim() : "";
        if (raw && raw !== "—") {
            var timeEl = document.createElement("time");
            timeEl.className = "ltr-token";
            timeEl.setAttribute("datetime", raw);
            timeEl.setAttribute("data-local-ts", raw);
            timeEl.textContent = formatLocalTimestamp(raw);
            td.appendChild(timeEl);
        } else {
            var span = document.createElement("span");
            span.className = "ltr-token";
            span.textContent = "—";
            td.appendChild(span);
        }
        return td;
    }

    function renderInstances(instances) {
        var tbody = document.getElementById("instances-tbody");
        if (!tbody) return;
        tbody.textContent = "";

        if (!instances || instances.length === 0) {
            var trEmpty = document.createElement("tr");
            var tdEmpty = document.createElement("td");
            tdEmpty.colSpan = 9;
            tdEmpty.className = "empty-row";
            tdEmpty.setAttribute("data-i18n", "empty.instances");
            tdEmpty.textContent = t("empty.instances");
            trEmpty.appendChild(tdEmpty);
            tbody.appendChild(trEmpty);
            return;
        }

        instances.forEach(function (vm) {
            var tr = document.createElement("tr");
            tr.appendChild(makeCell(vm.name, "col.instance", "mono"));
            tr.appendChild(makeCell(vm.pool_key, "col.pool_short", "mono"));
            tr.appendChild(makeCell(vm.zone, "col.zone", "mono"));
            tr.appendChild(makeCell(vm.template, "col.template", "mono"));
            tr.appendChild(makeCell(vm.repo, "col.repo", "mono"));
            tr.appendChild(makeCell(vm.app, "col.app_short", "mono"));

            var tdStatus = document.createElement("td");
            tdStatus.setAttribute("data-label-key", "col.status");
            tdStatus.setAttribute("data-label", t("col.status"));
            var stLow = String(vm.status || "running").toLowerCase();
            var pill = document.createElement("span");
            var stClass = VM_STATUS_CLASSES[stLow] || "";
            pill.className = stClass ? ("pill " + stClass) : "pill";
            if (stClass) {
                pill.setAttribute("data-i18n", "vm.status." + stLow);
                pill.textContent = t("vm.status." + stLow);
            } else {
                pill.textContent = vm.status || "—";
            }
            tdStatus.appendChild(pill);
            tr.appendChild(tdStatus);

            tr.appendChild(makeCell(vm.age, "col.age", "num mono"));

            var tdAct = document.createElement("td");
            tdAct.className = "actions";
            tdAct.setAttribute("data-label-key", "col.action");
            tdAct.setAttribute("data-label", t("col.action"));

            var form = document.createElement("form");
            form.method = "post";
            form.action = deleteUrl;
            form.className = "inline-form";

            [
                ["csrf_token", csrfToken],
                ["pool_key", vm.pool_key],
                ["zone", vm.zone],
                ["instance_name", vm.name],
            ].forEach(function (pair) {
                var hidden = document.createElement("input");
                hidden.type = "hidden";
                hidden.name = pair[0];
                hidden.value = pair[1];
                form.appendChild(hidden);
            });

            var btn = document.createElement("button");
            btn.type = "submit";
            btn.className = "btn-link btn-danger-link";
            btn.setAttribute("data-confirm", "confirm.delete_instance");
            btn.setAttribute("data-confirm-danger", "1");
            btn.setAttribute("data-i18n", "btn.delete");
            btn.setAttribute("data-tip", "tip.delete_instance");
            setNodeVars(btn, { name: vm.name, zone: vm.zone });
            btn.textContent = t("btn.delete");
            form.appendChild(btn);

            tdAct.appendChild(form);
            tr.appendChild(tdAct);
            tbody.appendChild(tr);
        });
    }

    function renderAnalytics(data) {
        var section = document.getElementById("analytics-section");
        if (!section) return;
        section.hidden = !data.analytics_enabled;

        var errBox = document.getElementById("analytics-error-box");
        if (errBox) {
            errBox.hidden = !data.analytics_error;
            errBox.textContent = data.analytics_error || "";
        }

        var summary = data.analytics_summary;
        if (!data.analytics_enabled || !summary) return;

        var poolTbody = document.getElementById("analytics-pool-tbody");
        if (poolTbody) {
            poolTbody.textContent = "";
            var byPool = summary.by_pool || [];
            if (byPool.length === 0) {
                var trE = document.createElement("tr");
                var tdE = document.createElement("td");
                tdE.colSpan = 6;
                tdE.className = "empty-row";
                tdE.setAttribute("data-i18n", "empty.analytics_pool");
                tdE.textContent = t("empty.analytics_pool");
                trE.appendChild(tdE);
                poolTbody.appendChild(trE);
            } else {
                byPool.forEach(function (row) {
                    var tr = document.createElement("tr");
                    tr.appendChild(makeCell(row.pool_key || "—", "col.pool_short", "mono"));
                    tr.appendChild(makeCell(String(row.created || 0), "col.created", "num mono"));
                    tr.appendChild(makeCell(String(row.completed || 0), "col.completed", "num mono"));
                    tr.appendChild(makeCell(String(row.failover || 0), "col.failover", "num mono"));
                    tr.appendChild(makeCell(String(row.failed || 0), "col.failed", "num mono"));
                    tr.appendChild(makeTimeCell(row.last_used_at, "col.last_used", "num mono"));
                    poolTbody.appendChild(tr);
                });
            }
        }

        var recentTbody = document.getElementById("analytics-recent-tbody");
        if (recentTbody) {
            recentTbody.textContent = "";
            var recent = summary.recent || [];
            if (recent.length === 0) {
                var trR = document.createElement("tr");
                var tdR = document.createElement("td");
                tdR.colSpan = 8;
                tdR.className = "empty-row";
                tdR.setAttribute("data-i18n", "empty.analytics_recent");
                tdR.textContent = t("empty.analytics_recent");
                trR.appendChild(tdR);
                recentTbody.appendChild(trR);
            } else {
                recent.forEach(function (ev) {
                    var tr = document.createElement("tr");
                    tr.appendChild(makeTimeCell(ev.created_at, "col.time", "mono"));
                    tr.appendChild(makeCell(ev.pool_key || "—", "col.pool_short", "mono"));
                    tr.appendChild(makeCell(ev.zone || "—", "col.zone", "mono"));
                    tr.appendChild(makeCell(ev.template || "—", "col.template", "mono"));
                    tr.appendChild(makeRepoCell(ev));
                    tr.appendChild(makeCell(ev.duration_text || "—", "col.duration", "num mono"));

                    var tdOut = document.createElement("td");
                    tdOut.setAttribute("data-label-key", "col.outcome");
                    tdOut.setAttribute("data-label", t("col.outcome"));
                    var outKey = String(ev.outcome || "").toLowerCase();
                    var pill = document.createElement("span");
                    pill.className = "pill" + (OUTCOME_CLASSES[outKey] ? " " + OUTCOME_CLASSES[outKey] : "");
                    if (OUTCOME_CLASSES[outKey]) {
                        pill.setAttribute("data-i18n", "outcome." + outKey);
                        pill.textContent = t("outcome." + outKey);
                    } else {
                        pill.textContent = ev.outcome || "—";
                    }
                    tdOut.appendChild(pill);
                    tr.appendChild(tdOut);

                    tr.appendChild(makeCell(ev.reason || "", "col.reason", "mono"));
                    recentTbody.appendChild(tr);
                });
            }
        }
    }

    function applyStateSnapshot(data) {
        var activeEl = document.getElementById("metric-active");
        var pendingEl = document.getElementById("metric-pending");
        if (activeEl) activeEl.textContent = String(data.active_count || 0);
        if (pendingEl) pendingEl.textContent = String(data.pending_count || 0);

        var analyticsBtn = document.getElementById("analytics-toggle-btn");
        var analyticsText = document.getElementById("analytics-state-text");
        if (analyticsBtn) analyticsBtn.classList.toggle("btn-active", Boolean(data.analytics_enabled));
        if (analyticsText) {
            var aKey = data.analytics_enabled ? "nav.on" : "nav.off";
            analyticsText.setAttribute("data-i18n", aKey);
            analyticsText.textContent = t(aKey);
        }

        var canSyncInputs = !state.dirty && !isEditingAnyForm();
        if (canSyncInputs && data.generation) {
            var genInput = document.getElementById("pools-generation-input");
            if (genInput) genInput.value = String(data.generation);
        }

        (data.pools || []).forEach(function (pool) {
            var cpuCell = document.querySelector('[data-pool-cpu="' + pool.key + '"]');
            var ssdCell = document.querySelector('[data-pool-ssd="' + pool.key + '"]');
            var statePill = document.querySelector('[data-pool-state="' + pool.key + '"]');
            var toggleBtn = document.querySelector('[data-pool-toggle="' + pool.key + '"]');
            var removeBtn = document.querySelector('[data-pool-remove="' + pool.key + '"]');
            if (cpuCell) cpuCell.textContent = pool.cpu_text;
            if (ssdCell) ssdCell.textContent = pool.ssd_text;
            if (statePill) {
                var code = pool.state_code || "active";
                var cdRem = pool.cooldown_rem || 0;
                statePill.className = "pill " + pool.state_class;
                statePill.setAttribute("data-state-code", code);
                statePill.setAttribute("data-cooldown-rem", String(cdRem));
                statePill.setAttribute("data-i18n", "pool.state." + code);
                setNodeVars(statePill, code === "cooldown" ? { sec: cdRem } : null);
                statePill.textContent = t("pool.state." + code, code === "cooldown" ? { sec: cdRem } : null);
            }
            if (toggleBtn) {
                var needsResume = Boolean(pool.archived || !pool.enabled);
                var tKey = needsResume ? "btn.resume" : "btn.pause";
                var tipKey = needsResume ? "tip.pool_resume" : "tip.pool_pause";
                toggleBtn.setAttribute("data-i18n", tKey);
                toggleBtn.setAttribute("data-tip", tipKey);
                setNodeVars(toggleBtn, { key: pool.key });
                toggleBtn.textContent = t(tKey);
            }
            if (removeBtn) {
                var archiving = Boolean(!pool.archived || pool.vm_count > 0);
                var rKey = archiving ? "btn.archive" : "btn.remove";
                var cKey = archiving ? "confirm.archive_pool" : "confirm.remove_pool";
                var rTip = archiving ? "tip.pool_archive" : "tip.pool_remove";
                removeBtn.setAttribute("data-i18n", rKey);
                removeBtn.setAttribute("data-confirm", cKey);
                removeBtn.setAttribute("data-tip", rTip);
                setNodeVars(removeBtn, { key: pool.key });
                removeBtn.textContent = t(rKey);
            }
            if (canSyncInputs && poolsForm) {
                var zIn = poolsForm.querySelector('input[name="zones_' + pool.key + '"]');
                var tIn = poolsForm.querySelector('input[name="templates_' + pool.key + '"]');
                var wIn = poolsForm.querySelector('input[name="weight_' + pool.key + '"]');
                var zVal = (pool.zones || []).join(", ");
                var tVal = (pool.allowed_templates || []).join(", ");
                var wVal = String(pool.weight);
                if (zIn) {
                    zIn.value = zVal;
                    zIn.setAttribute("data-initial", zVal);
                }
                if (tIn) {
                    tIn.value = tVal;
                    tIn.setAttribute("data-initial", tVal);
                }
                if (wIn) {
                    wIn.value = wVal;
                    wIn.setAttribute("data-initial", wVal);
                }
            }
        });

        renderInstances(data.instances || []);
        renderAnalytics(data);
        if (state.tipTarget && !state.tipTarget.isConnected) {
            hideTooltip();
        }

        state.lastSyncMs = Date.now();
        if (syncAgeEl && syncAgeEl.getAttribute("data-i18n") === "sync.sign_in_again") {
            syncAgeEl.setAttribute("data-i18n", "sync.just_now");
        }
        if (autoToggleBtn && autoToggleBtn.classList.contains("state-error")) {
            autoToggleBtn.classList.remove("state-error");
            autoToggleBtn.classList.toggle("btn-active", state.autoRefresh);
            var autoLbl = document.getElementById("auto-refresh-label");
            if (autoLbl) {
                var aLblKey = state.autoRefresh ? "nav.auto_10s" : "nav.auto_off";
                autoLbl.setAttribute("data-i18n", aLblKey);
                autoLbl.textContent = t(aLblKey);
            }
        }
        updateSyncAgeLabel();
    }

    function isEditingAnyForm() {
        if (document.querySelector("dialog.ui-dialog[open]")) return true;
        if (document.querySelector(".ui-select.is-open")) return true;
        var active = document.activeElement;
        if (!active || (active.tagName !== "INPUT" && active.tagName !== "SELECT" && active.tagName !== "TEXTAREA")) {
            return false;
        }
        return Boolean(poolsForm && poolsForm.contains(active));
    }

    function markSessionExpired() {
        state.autoRefresh = false;
        if (autoToggleBtn) {
            autoToggleBtn.classList.remove("btn-active");
            autoToggleBtn.classList.add("state-error");
        }
        var lbl = document.getElementById("auto-refresh-label");
        if (lbl) {
            lbl.setAttribute("data-i18n", "sync.expired");
            lbl.textContent = t("sync.expired");
        }
        if (syncAgeEl) {
            syncAgeEl.setAttribute("data-i18n", "sync.sign_in_again");
            syncAgeEl.textContent = t("sync.sign_in_again");
        }
    }

    function abortRefreshNow() {
        if (!state.refreshController) return;
        state.refreshController.abort();
        state.refreshController = null;
    }

    function refreshNow(force) {
        if (!stateUrl || state.refreshInFlight || state.submitting) return;
        if (!force && (document.hidden || state.dirty || isEditingAnyForm())) return;

        state.refreshInFlight = true;
        if (manualRefreshBtn) manualRefreshBtn.classList.add("is-spinning");

        var url = force ? stateUrl + (stateUrl.indexOf("?") === -1 ? "?force=1" : "&force=1") : stateUrl;
        var controller = typeof AbortController === "function" ? new AbortController() : null;
        state.refreshController = controller;
        var timeoutId = controller ? setTimeout(function () { controller.abort(); }, 15000) : null;
        var opts = { headers: { Accept: "application/json" } };
        if (controller) opts.signal = controller.signal;

        fetch(url, opts)
            .then(function (r) {
                if (r.status === 403) {
                    markSessionExpired();
                    return null;
                }
                if (r.status === 401) {
                    if (!loginUrl || state.dirty || isEditingAnyForm()) {
                        markSessionExpired();
                        return null;
                    }
                    state.autoRefresh = false;
                    window.location.assign(loginUrl);
                    return null;
                }
                return r.json();
            })
            .then(function (data) {
                if (!data) return;
                if (!force && (state.dirty || isEditingAnyForm())) return;
                applyStateSnapshot(data);
            })
            .catch(function () {
                // Keep existing view on transient network hiccup, timeout, or aborted poll.
            })
            .finally(function () {
                if (timeoutId) clearTimeout(timeoutId);
                if (state.refreshController === controller) {
                    state.refreshController = null;
                }
                state.refreshInFlight = false;
                if (manualRefreshBtn) manualRefreshBtn.classList.remove("is-spinning");
            });
    }

    document.addEventListener("submit", function (ev) {
        abortRefreshNow();
        if (!ev.defaultPrevented) {
            state.submitting = true;
        }
    });

    window.addEventListener("pageshow", function () {
        state.submitting = false;
    });

    window.addEventListener("beforeunload", function (ev) {
        if (state.dirty) {
            ev.preventDefault();
            ev.returnValue = "";
        }
    });

    if (autoToggleBtn) {
        autoToggleBtn.addEventListener("click", function () {
            state.autoRefresh = !state.autoRefresh;
            autoToggleBtn.classList.toggle("btn-active", state.autoRefresh);
            autoToggleBtn.classList.remove("state-error");
            var lbl = document.getElementById("auto-refresh-label");
            if (lbl) {
                var key = state.autoRefresh ? "nav.auto_10s" : "nav.auto_off";
                lbl.setAttribute("data-i18n", key);
                lbl.textContent = t(key);
            }
            if (state.autoRefresh) refreshNow(true);
        });
    }

    if (manualRefreshBtn) {
        manualRefreshBtn.addEventListener("click", function () {
            refreshNow(true);
        });
    }

    setInterval(function () {
        if (state.autoRefresh) {
            refreshNow(false);
        }
    }, 10000);

    setInterval(updateSyncAgeLabel, 1000);

    document.addEventListener("visibilitychange", function () {
        if (!document.hidden && state.autoRefresh) {
            refreshNow(false);
        }
    });

    hydrateLocalTimestamps(document);
    syncInitialLang();
})();
