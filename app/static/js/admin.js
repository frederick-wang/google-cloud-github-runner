(function () {
    "use strict";

    var root = document.documentElement;
    var body = document.body;
    var tooltipEl = document.getElementById("ui-tooltip");

    var state = {
        lang: root.getAttribute("data-lang") === "zh" ? "zh" : "en",
        autoRefresh: true,
        dirty: false,
        lastSyncMs: Date.now(),
        refreshInFlight: false,
        tipTarget: null,
        tipTimer: null,
        tipLastHideMs: 0,
    };

    function getCookie(name) {
        var match = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
        return match ? decodeURIComponent(match[1]) : "";
    }

    function setCookie(name, value) {
        document.cookie = name + "=" + encodeURIComponent(value) + "; path=/admin; max-age=31536000; SameSite=Lax";
    }

    function t(en, zh) {
        return state.lang === "zh" ? zh : en;
    }

    function applyLanguage(lang) {
        state.lang = lang === "zh" ? "zh" : "en";
        root.setAttribute("data-lang", state.lang);
        root.setAttribute("lang", state.lang);
        document.title = t("Runner Pool", "Runner 资源池");

        try {
            localStorage.setItem("admin_lang", state.lang);
        } catch (e) {
            // Ignore storage restrictions.
        }
        setCookie("admin_lang", state.lang);

        var langBtn = document.getElementById("lang-toggle");
        if (langBtn) {
            langBtn.textContent = state.lang === "zh" ? "EN" : "中文";
        }

        document.querySelectorAll("[data-i18n-en]").forEach(function (el) {
            var txt = el.getAttribute("data-i18n-" + state.lang);
            if (txt !== null) {
                el.textContent = txt;
            }
        });

        document.querySelectorAll("[data-ph-en]").forEach(function (el) {
            var ph = el.getAttribute("data-ph-" + state.lang);
            if (ph !== null) {
                el.setAttribute("placeholder", ph);
            }
        });

        document.querySelectorAll("[data-label-en]").forEach(function (el) {
            var lbl = el.getAttribute("data-label-" + state.lang);
            if (lbl !== null) {
                el.setAttribute("data-label", lbl);
            }
        });

        updateSyncAgeLabel();
        if (state.tipTarget && tooltipEl && !tooltipEl.hidden) {
            showTooltip(state.tipTarget, true);
        }
    }

    // --- Custom fixed-position tooltip portal (zero native title attributes) ---

    function findTipOwner(node) {
        if (!node || node.nodeType !== 1) return null;
        return node.closest("[data-tip-en], [data-tip-zh]");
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

    function showTooltip(target, immediate) {
        if (!tooltipEl || !target) return;
        var text = target.getAttribute("data-tip-" + state.lang) || target.getAttribute("data-tip-en");
        if (!text) return;

        clearTimeout(state.tipTimer);
        var warm = Date.now() - state.tipLastHideMs < 300;
        var delay = immediate || warm ? 0 : 120;

        state.tipTimer = setTimeout(function () {
            if (!target.isConnected) return;
            state.tipTarget = target;
            tooltipEl.textContent = text;
            tooltipEl.hidden = false;
            positionTooltip(target);
            tooltipEl.classList.add("is-visible");
        }, delay);
    }

    function hideTooltip() {
        clearTimeout(state.tipTimer);
        state.tipTarget = null;
        if (!tooltipEl || tooltipEl.hidden) return;
        state.tipLastHideMs = Date.now();
        tooltipEl.classList.remove("is-visible");
        tooltipEl.hidden = true;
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
            var owner = findTipOwner(ev.target);
            if (owner) {
                showTooltip(owner, true);
            }
        });
        document.addEventListener("focusout", function () {
            hideTooltip();
        });
        document.addEventListener("keydown", function (ev) {
            if (ev.key === "Escape") {
                hideTooltip();
            }
        });
        document.addEventListener("pointerdown", function () {
            hideTooltip();
        });
        window.addEventListener("scroll", hideTooltip, true);
        window.addEventListener("resize", hideTooltip);
    }

    // --- Language toggle + initial preference sync ---

    var langToggle = document.getElementById("lang-toggle");
    if (langToggle) {
        langToggle.addEventListener("click", function () {
            applyLanguage(state.lang === "zh" ? "en" : "zh");
        });
    }

    (function syncInitialLang() {
        var qs = new URLSearchParams(window.location.search).get("lang");
        if (qs === "zh" || qs === "en") {
            applyLanguage(qs);
            return;
        }
        var saved = getCookie("admin_lang");
        if (!saved) {
            try {
                saved = localStorage.getItem("admin_lang") || "";
            } catch (e) {
                saved = "";
            }
        }
        if ((saved === "zh" || saved === "en") && saved !== state.lang) {
            applyLanguage(saved);
        }
    })();

    // --- Localized confirmation dialogs ---

    document.addEventListener("click", function (ev) {
        var btn = ev.target.closest("button[type='submit']");
        if (!btn) return;
        if (state.dirty && btn.id !== "save-pools-btn") {
            var dirtyMsg = t(
                "You have unsaved pool edits that will be lost. Continue?",
                "当前有尚未保存的池子修改，继续操作会丢失这些修改，确认继续吗？"
            );
            if (!window.confirm(dirtyMsg)) {
                ev.preventDefault();
                return;
            }
        }
        var msg = btn.getAttribute("data-confirm-" + state.lang) || btn.getAttribute("data-confirm-en");
        if (msg && !window.confirm(msg)) {
            ev.preventDefault();
        }
    });

    document.addEventListener("submit", function (ev) {
        var form = ev.target;
        if (!form || !form.getAttribute) return;
        var msg = form.getAttribute("data-confirm-" + state.lang) || form.getAttribute("data-confirm-en");
        if (msg && !window.confirm(msg)) {
            ev.preventDefault();
        }
    });

    // --- Copy buttons ---

    function copyText(text, btn) {
        function markCopied() {
            var origEn = btn.getAttribute("data-i18n-en") || btn.textContent;
            var origZh = btn.getAttribute("data-i18n-zh") || origEn;
            btn.textContent = t("Copied", "已复制");
            btn.classList.add("btn-active");
            setTimeout(function () {
                btn.classList.remove("btn-active");
                btn.textContent = state.lang === "zh" ? origZh : origEn;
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

    // Exit early on login page (only language & tooltips are needed).
    if (!body.classList.contains("admin-body")) {
        return;
    }

    var csrfToken = body.getAttribute("data-csrf") || "";
    var stateUrl = body.getAttribute("data-state-url") || "";
    var preflightUrl = body.getAttribute("data-preflight-url") || "";
    var manifestUrl = body.getAttribute("data-manifest-url") || "";
    var deleteUrl = body.getAttribute("data-delete-url") || "";
    var cpProject = body.getAttribute("data-cp-project") || "<control-plane-project>";
    var cpRegion = body.getAttribute("data-cp-region") || "asia-east2";
    var cpSa = body.getAttribute("data-cp-sa") || ("github-runners-manager@" + cpProject + ".iam.gserviceaccount.com");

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

    // --- Guided + Add pool onboarding drawer & dynamic snippets ---

    var toggleAddBtn = document.getElementById("toggle-add-pool-btn");
    var addDrawer = document.getElementById("add-pool-drawer");
    var newProjectInput = document.getElementById("new-project-input");
    var newZonesInput = document.getElementById("new-zones-input");
    var newTemplatesInput = document.getElementById("new-templates-input");
    var snippet1 = document.getElementById("snippet-step1");
    var snippet2 = document.getElementById("snippet-step2");
    var copyStep1Btn = document.getElementById("copy-step1-btn");
    var copyStep2Btn = document.getElementById("copy-step2-btn");
    var preflightBtn = document.getElementById("preflight-btn");
    var preflightBox = document.getElementById("preflight-results");

    var PROJECT_ID_RE = /^[a-z][a-z0-9-]{4,28}[a-z0-9]$/;
    var ZONE_RE = /^[a-z]+-[a-z]+\d+-[a-f]$/;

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
                "# Run with worker project owner account:",
                "gcloud services enable compute.googleapis.com iam.googleapis.com \\",
                "  cloudresourcemanager.googleapis.com serviceusage.googleapis.com \\",
                "  --project='" + proj + "'",
                "WORKER_NUM=$(gcloud projects describe '" + proj + "' --format='value(projectNumber)')",
                "",
                "# Run with control-plane project owner account:",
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

    if (toggleAddBtn && addDrawer) {
        toggleAddBtn.addEventListener("click", function () {
            var opening = addDrawer.hidden;
            addDrawer.hidden = !opening;
            toggleAddBtn.setAttribute("aria-expanded", opening ? "true" : "false");
            toggleAddBtn.classList.toggle("btn-active", opening);
            if (opening) {
                updateOnboardingSnippets();
                var keyInput = document.getElementById("new-key-input");
                if (keyInput) keyInput.focus();
            }
        });
    }

    if (newProjectInput) newProjectInput.addEventListener("input", updateOnboardingSnippets);
    if (newZonesInput) newZonesInput.addEventListener("input", updateOnboardingSnippets);
    updateOnboardingSnippets();

    function renderPreflightResults(data) {
        if (!preflightBox) return;
        preflightBox.textContent = "";

        if (data.error && (!data.checks || Object.keys(data.checks).length === 0)) {
            var errPill = document.createElement("span");
            errPill.className = "pill state-error";
            errPill.textContent = data.error;
            preflightBox.appendChild(errPill);
            return;
        }

        var labels = {
            quotas: { en: "Quotas", zh: "配额" },
            templates: { en: "Templates", zh: "模板" },
            zones: { en: "Zones", zh: "可用区" },
        };

        ["quotas", "templates", "zones"].forEach(function (k) {
            var item = data.checks && data.checks[k];
            if (!item) return;
            var pill = document.createElement("span");
            pill.className = "pill " + (item.ok ? "state-active" : "state-error");
            var suffix = ": " + (item.ok ? "OK" : "FAIL") + " · " + (item.detail || "");
            pill.setAttribute("data-i18n-en", labels[k].en + suffix);
            pill.setAttribute("data-i18n-zh", labels[k].zh + suffix);
            pill.textContent = t(labels[k].en, labels[k].zh) + suffix;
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
                preflightBox.textContent = t("Testing cross-project IAM & templates...", "正在检测跨项目 IAM、配额与模板...");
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

    // --- Zero-CLI GitHub App Manifest onboarding drawer ---

    var toggleAddAppBtn = document.getElementById("toggle-add-app-btn");
    var addAppDrawer = document.getElementById("add-app-drawer");
    var addAppForm = document.getElementById("add-app-form");
    var appTargetSelect = document.getElementById("app-target-select");
    var appOrgField = document.getElementById("app-org-field");
    var appKeyInput = document.getElementById("app-key-input");
    var appOrgInput = document.getElementById("app-org-input");
    var appManifestBtn = document.getElementById("app-manifest-submit");
    var addAppError = document.getElementById("add-app-error");

    if (toggleAddAppBtn && addAppDrawer) {
        toggleAddAppBtn.addEventListener("click", function () {
            var opening = addAppDrawer.hidden;
            addAppDrawer.hidden = !opening;
            toggleAddAppBtn.setAttribute("aria-expanded", opening ? "true" : "false");
            toggleAddAppBtn.classList.toggle("btn-active", opening);
            if (opening && appKeyInput) {
                appKeyInput.focus();
            }
        });
    }

    function syncAppTargetField() {
        if (!appTargetSelect || !appOrgField) return;
        var isOrg = appTargetSelect.value === "org";
        appOrgField.hidden = !isOrg;
        if (appOrgInput) {
            appOrgInput.required = isOrg;
            if (!isOrg) appOrgInput.value = "";
        }
    }

    if (appTargetSelect && appOrgField) {
        appTargetSelect.addEventListener("change", syncAppTargetField);
        syncAppTargetField();
    }

    if (addAppForm && manifestUrl) {
        addAppForm.addEventListener("submit", function (ev) {
            ev.preventDefault();
            if (addAppError) addAppError.textContent = "";
            if (appManifestBtn) appManifestBtn.disabled = true;

            var targetType = appTargetSelect ? appTargetSelect.value : "org";
            var payload = {
                app_key: appKeyInput ? appKeyInput.value.trim() : "",
                target_type: targetType,
                org_name: targetType === "org" && appOrgInput ? appOrgInput.value.trim() : "",
            };

            fetch(manifestUrl, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrfToken,
                },
                body: JSON.stringify(payload),
            })
                .then(function (r) {
                    return r.json().then(function (data) {
                        return { status: r.status, data: data };
                    });
                })
                .then(function (res) {
                    if (res.status >= 400 || !res.data.github_action_url) {
                        if (addAppError) {
                            var pill = document.createElement("span");
                            pill.className = "pill state-error";
                            pill.textContent = (res.data && res.data.error) || "Request failed";
                            addAppError.textContent = "";
                            addAppError.appendChild(pill);
                        }
                        if (appManifestBtn) appManifestBtn.disabled = false;
                        return;
                    }
                    var postForm = document.createElement("form");
                    postForm.method = "post";
                    postForm.action = res.data.github_action_url;
                    var hidden = document.createElement("input");
                    hidden.type = "hidden";
                    hidden.name = "manifest";
                    hidden.value = res.data.manifest;
                    postForm.appendChild(hidden);
                    document.body.appendChild(postForm);
                    postForm.submit();
                })
                .catch(function (err) {
                    if (addAppError) {
                        var pill = document.createElement("span");
                        pill.className = "pill state-error";
                        pill.textContent = String(err);
                        addAppError.textContent = "";
                        addAppError.appendChild(pill);
                    }
                    if (appManifestBtn) appManifestBtn.disabled = false;
                });
        });
    }

    // --- Smart 10s auto-refresh (pauses while editing or hidden) ---

    var autoToggleBtn = document.getElementById("auto-refresh-toggle");
    var manualRefreshBtn = document.getElementById("manual-refresh-btn");
    var syncAgeEl = document.getElementById("sync-age");

    function updateSyncAgeLabel() {
        if (!syncAgeEl) return;
        var secs = Math.max(0, Math.floor((Date.now() - state.lastSyncMs) / 1000));
        if (secs < 2) {
            syncAgeEl.textContent = t("Just updated", "刚刚更新");
        } else {
            syncAgeEl.textContent = t("Updated " + secs + "s ago", secs + " 秒前更新");
        }
    }

    function makeCell(text, labelEn, labelZh, classes) {
        var td = document.createElement("td");
        if (classes) td.className = classes;
        td.setAttribute("data-label-en", labelEn);
        td.setAttribute("data-label-zh", labelZh);
        td.setAttribute("data-label", t(labelEn, labelZh));
        td.textContent = text;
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
            tdEmpty.setAttribute("data-i18n-en", "No active instances");
            tdEmpty.setAttribute("data-i18n-zh", "当前无运行中实例");
            tdEmpty.textContent = t("No active instances", "当前无运行中实例");
            trEmpty.appendChild(tdEmpty);
            tbody.appendChild(trEmpty);
            return;
        }

        instances.forEach(function (vm) {
            var tr = document.createElement("tr");
            tr.appendChild(makeCell(vm.name, "Instance", "实例名", "mono"));
            tr.appendChild(makeCell(vm.pool_key, "Pool", "池", "mono"));
            tr.appendChild(makeCell(vm.zone, "Zone", "可用区", "mono"));
            tr.appendChild(makeCell(vm.template, "Template", "模板", "mono"));
            tr.appendChild(makeCell(vm.repo, "Repo", "仓库", "mono"));
            tr.appendChild(makeCell(vm.app, "App", "应用", "mono"));

            var tdStatus = document.createElement("td");
            tdStatus.setAttribute("data-label-en", "Status");
            tdStatus.setAttribute("data-label-zh", "状态");
            tdStatus.setAttribute("data-label", t("Status", "状态"));
            var pill = document.createElement("span");
            pill.className = "pill state-active";
            pill.textContent = vm.status;
            tdStatus.appendChild(pill);
            tr.appendChild(tdStatus);

            tr.appendChild(makeCell(vm.age, "Age", "运行时长", "num mono"));

            var tdAct = document.createElement("td");
            tdAct.className = "actions";
            tdAct.setAttribute("data-label-en", "Action");
            tdAct.setAttribute("data-label-zh", "操作");
            tdAct.setAttribute("data-label", t("Action", "操作"));

            var form = document.createElement("form");
            form.method = "post";
            form.action = deleteUrl;
            form.className = "inline-form";
            form.setAttribute("data-confirm-en", "Terminate " + vm.name + "?");
            form.setAttribute("data-confirm-zh", "确认立即销毁 " + vm.name + "？");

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
            btn.setAttribute("data-i18n-en", "Delete");
            btn.setAttribute("data-i18n-zh", "销毁");
            btn.setAttribute("data-tip-en", "Force-delete runner VM " + vm.name + " in " + vm.zone);
            btn.setAttribute("data-tip-zh", "强制删除位于 " + vm.zone + " 的实例 " + vm.name);
            btn.textContent = t("Delete", "销毁");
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
                tdE.setAttribute("data-i18n-en", "No recorded events yet");
                tdE.setAttribute("data-i18n-zh", "暂无已记录的调度事件");
                tdE.textContent = t("No recorded events yet", "暂无已记录的调度事件");
                trE.appendChild(tdE);
                poolTbody.appendChild(trE);
            } else {
                byPool.forEach(function (row) {
                    var tr = document.createElement("tr");
                    tr.appendChild(makeCell(row.pool_key || "—", "Pool", "池", "mono"));
                    tr.appendChild(makeCell(String(row.created || 0), "Created", "已建机", "num mono"));
                    tr.appendChild(makeCell(String(row.completed || 0), "Completed", "已完成", "num mono"));
                    tr.appendChild(makeCell(String(row.failover || 0), "Failover", "故障转移", "num mono"));
                    tr.appendChild(makeCell(String(row.failed || 0), "Failed", "失败", "num mono"));
                    var ts = row.last_used_at ? row.last_used_at.slice(0, 19).replace("T", " ") : "—";
                    tr.appendChild(makeCell(ts, "Last Used", "最近使用", "num mono"));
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
                tdR.colSpan = 7;
                tdR.className = "empty-row";
                tdR.setAttribute("data-i18n-en", "No recent events");
                tdR.setAttribute("data-i18n-zh", "暂无近期记录");
                tdR.textContent = t("No recent events", "暂无近期记录");
                trR.appendChild(tdR);
                recentTbody.appendChild(trR);
            } else {
                recent.forEach(function (ev) {
                    var tr = document.createElement("tr");
                    var ts = ev.created_at ? ev.created_at.slice(0, 19).replace("T", " ") : "—";
                    tr.appendChild(makeCell(ts, "Time", "时间", "mono"));
                    tr.appendChild(makeCell(ev.pool_key || "—", "Pool", "池", "mono"));
                    tr.appendChild(makeCell(ev.zone || "—", "Zone", "可用区", "mono"));
                    tr.appendChild(makeCell(ev.template || "—", "Template", "模板", "mono"));
                    tr.appendChild(makeCell(ev.repo || "—", "Repo", "仓库", "mono"));

                    var tdOut = document.createElement("td");
                    tdOut.setAttribute("data-label-en", "Outcome");
                    tdOut.setAttribute("data-label-zh", "结果");
                    tdOut.setAttribute("data-label", t("Outcome", "结果"));
                    var pill = document.createElement("span");
                    pill.className = "pill";
                    pill.textContent = ev.outcome || "—";
                    tdOut.appendChild(pill);
                    tr.appendChild(tdOut);

                    tr.appendChild(makeCell(ev.reason || "", "Reason", "原因", "mono"));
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
            analyticsText.setAttribute("data-i18n-en", data.analytics_enabled ? "On" : "Off");
            analyticsText.setAttribute("data-i18n-zh", data.analytics_enabled ? "开" : "关");
            analyticsText.textContent = data.analytics_enabled ? t("On", "开") : t("Off", "关");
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
                statePill.className = "pill " + pool.state_class;
                statePill.setAttribute("data-i18n-en", pool.state_label_en);
                statePill.setAttribute("data-i18n-zh", pool.state_label_zh);
                statePill.textContent = state.lang === "zh" ? pool.state_label_zh : pool.state_label_en;
            }
            if (toggleBtn) {
                var needsResume = Boolean(pool.archived || !pool.enabled);
                toggleBtn.setAttribute("data-i18n-en", needsResume ? "Resume" : "Pause");
                toggleBtn.setAttribute("data-i18n-zh", needsResume ? "恢复" : "暂停");
                toggleBtn.setAttribute(
                    "data-tip-en",
                    needsResume
                        ? "Re-enable dispatching new jobs to " + pool.key
                        : "Pause new dispatches to " + pool.key + " without interrupting running VMs"
                );
                toggleBtn.setAttribute(
                    "data-tip-zh",
                    needsResume
                        ? "恢复向 " + pool.key + " 分配新作业"
                        : "暂停向 " + pool.key + " 派发新作业，运行中 VM 不受影响"
                );
                toggleBtn.textContent = needsResume ? t("Resume", "恢复") : t("Pause", "暂停");
            }
            if (removeBtn) {
                var archiving = pool.vm_count > 0;
                removeBtn.setAttribute("data-i18n-en", archiving ? "Archive" : "Remove");
                removeBtn.setAttribute("data-i18n-zh", archiving ? "归档" : "移除");
                removeBtn.setAttribute("data-confirm-en", (archiving ? "Archive" : "Remove") + " pool " + pool.key + "?");
                removeBtn.setAttribute("data-confirm-zh", (archiving ? "归档" : "移除") + "池 " + pool.key + "？");
                removeBtn.setAttribute(
                    "data-tip-en",
                    archiving
                        ? "Archive pool while active VMs finish draining (stops new jobs)"
                        : "Remove idle pool from configuration"
                );
                removeBtn.setAttribute(
                    "data-tip-zh",
                    archiving
                        ? "归档工作池并等待运行中 VM 排空，不再分配新作业"
                        : "从配置中移除空闲工作池"
                );
                removeBtn.textContent = archiving ? t("Archive", "归档") : t("Remove", "移除");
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
        updateSyncAgeLabel();
    }

    function isEditingAnyForm() {
        var active = document.activeElement;
        if (!active || (active.tagName !== "INPUT" && active.tagName !== "SELECT" && active.tagName !== "TEXTAREA")) {
            return false;
        }
        return Boolean(
            (poolsForm && poolsForm.contains(active)) ||
            (addDrawer && addDrawer.contains(active)) ||
            (addAppDrawer && addAppDrawer.contains(active))
        );
    }

    function markSessionExpired() {
        state.autoRefresh = false;
        if (autoToggleBtn) {
            autoToggleBtn.classList.remove("btn-active");
            autoToggleBtn.classList.add("state-error");
        }
        var lbl = document.getElementById("auto-refresh-label");
        if (lbl) {
            lbl.setAttribute("data-i18n-en", "Session expired");
            lbl.setAttribute("data-i18n-zh", "登录已过期");
            lbl.textContent = t("Session expired", "登录已过期");
        }
        if (syncAgeEl) {
            syncAgeEl.textContent = t("Sign in again to resume", "请重新登录");
        }
    }

    function refreshNow(force) {
        if (!stateUrl || state.refreshInFlight) return;
        if (!force && (document.hidden || state.dirty || isEditingAnyForm())) return;

        state.refreshInFlight = true;
        if (manualRefreshBtn) manualRefreshBtn.classList.add("is-spinning");

        var url = force ? stateUrl + (stateUrl.indexOf("?") === -1 ? "?force=1" : "&force=1") : stateUrl;
        var controller = typeof AbortController === "function" ? new AbortController() : null;
        var timeoutId = controller ? setTimeout(function () { controller.abort(); }, 15000) : null;
        var opts = { headers: { Accept: "application/json" } };
        if (controller) opts.signal = controller.signal;

        fetch(url, opts)
            .then(function (r) {
                if (r.status === 401 || r.status === 403) {
                    markSessionExpired();
                    return null;
                }
                return r.json();
            })
            .then(function (data) {
                if (data) applyStateSnapshot(data);
            })
            .catch(function () {
                // Keep existing view on transient network hiccup or timeout.
            })
            .finally(function () {
                if (timeoutId) clearTimeout(timeoutId);
                state.refreshInFlight = false;
                if (manualRefreshBtn) manualRefreshBtn.classList.remove("is-spinning");
            });
    }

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
            var lbl = document.getElementById("auto-refresh-label");
            if (lbl) {
                lbl.setAttribute("data-i18n-en", state.autoRefresh ? "Auto 10s" : "Auto Off");
                lbl.setAttribute("data-i18n-zh", state.autoRefresh ? "自动 10s" : "自动关");
                lbl.textContent = state.autoRefresh ? t("Auto 10s", "自动 10s") : t("Auto Off", "自动关");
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
})();
