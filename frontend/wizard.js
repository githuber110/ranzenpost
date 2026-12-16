(function () {
  const el = (tag, attrs = {}, children = []) => {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (key === "class") node.className = value;
      else if (key === "html") node.innerHTML = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (value !== null && value !== undefined && value !== false) node.setAttribute(key, value);
    }
    for (const child of [].concat(children)) {
      if (child || child === 0) node.append(child.nodeType ? child : document.createTextNode(child));
    }
    return node;
  };

  function requestBase() {
    const url = new URL(document.baseURI || window.location.href);
    url.search = "";
    url.hash = "";
    const path = url.pathname;
    const cut = path.lastIndexOf("/") + 1;
    const last = path.slice(cut);
    url.pathname = last.includes(".") ? path.slice(0, cut) : path.endsWith("/") ? path : `${path}/`;
    return url.toString();
  }

  const REQUEST_BASE = requestBase();
  const requestUrl = (path) => new URL(path, REQUEST_BASE).toString();

  async function api(method, path, body) {
    const opts = { method, headers: { "X-Ranzenpost-App": "1" } };
    if (body) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(requestUrl(path), opts);
    if (!res.ok) throw new Error("http " + res.status);
    return res.json();
  }

  let phonesDone = false;

  function label(key, vars) {
    return window.t ? window.t(key, vars) : key;
  }

  function countLabel(key, count) {
    return window.tCount ? window.tCount(key, count) : label(key, { count });
  }

  const CODE_WINDOW_SECONDS = 31;

  function removalMinutes(count) {
    return Math.max(1, Math.ceil(((count + 1) * CODE_WINDOW_SECONDS) / 60));
  }

  function need(fieldKey) {
    return label("wizard.need", { field: label(fieldKey) });
  }

  const WIZARD_TEXTS = {
    back: "common.back",
    goal: "wizard.progress.goal",
    progress: "wizard.progress",
    progressTotal: "wizard.progress.total",
    failed: "wizard.error.service.text",
  };

  async function saveLanguage(choice, after) {
    if (window.applyLanguageChoice) await window.applyLanguageChoice(choice);
    let saved = false;
    try {
      await api("POST", "api/config", { language: choice });
      saved = true;
    } catch (error) {
      saved = false;
    }
    if (window.rememberLanguageChoice) window.rememberLanguageChoice(choice, saved);
    after();
  }

  function languageRow(onChange) {
    const choices = window.languageChoices ? window.languageChoices() : ["system"];
    const active = window.currentLanguageChoice ? window.currentLanguageChoice() : "system";
    const select = el("select", { class: "wz-input wz-language", "aria-label": label("wizard.language.label") });
    for (const choice of choices) {
      const option = el("option", { value: choice }, label(`language.${choice}`));
      if (choice === active) option.selected = true;
      select.append(option);
    }
    select.addEventListener("change", () => saveLanguage(select.value, onChange));
    return el("label", { class: "wz-language-row" }, [
      el("span", { class: "wz-label" }, label("wizard.language.label")),
      select,
    ]);
  }

  function stepList(state) {
    const steps = state && state.has_2fa === false ? ["url", "login", "child"] : ["url", "login", "connect", "child"];
    return steps.concat(["phones"]);
  }

  function errorText(err) {
    if (err && err.message_key) return label(err.message_key, err.message_vars);
    return (err && err.message) || "";
  }

  function renderWizard(container, onDone, options) {
    const onCancel = options && typeof options.onCancel === "function" ? options.onCancel : null;
    phonesDone = false;
    let wzState = {};
    let pauseEnd = 0;
    let pauseTimer = null;
    let flow = null;
    let fields = {};
    let draft = { url: "", username: "" };
    let children = { status: "idle", list: [], picked: "" };
    let modules = null;
    let school = { status: "idle", phones: [], regions: [], region: "", suggestion: null, rows: [], select: null, typed: null };

    const mount = (node) => container.replaceChildren(node);

    let bannerSerial = 0;

    function reportBlock() {
      const err = wzState && wzState.error;
      if (!err || err.code === "paused" || typeof window.reportSaveBlock !== "function") return null;
      return window.reportSaveBlock();
    }

    function errorBanner() {
      const err = wzState && wzState.error;
      if (!err) return null;
      const paused = err.code === "paused";
      if (paused && !pauseLeft()) return null;
      const text = errorText(err);
      if (!text) return null;
      bannerSerial += 1;
      return el("div", { class: paused ? "wz-error wz-error-pause" : "wz-error", role: "alert", "data-attempt": String(bannerSerial) }, text);
    }

    function loadingCard() {
      return el("div", { class: "wz" }, [el("div", { class: "card wz-card wz-loading" }, label("common.loading"))]);
    }

    function fatalCard(title, text) {
      return el("div", { class: "wz" }, [
        el("div", { class: "card wz-card" }, [
          el("h2", { class: "wz-title" }, title),
          el("p", { class: "wz-sub" }, text),
          el("button", { class: "btn-primary", type: "button", onclick: load }, label("common.retry")),
        ]),
      ]);
    }

    function waitClock(seconds) {
      const digits = new Intl.NumberFormat(document.documentElement.lang || undefined, { useGrouping: false });
      const pad = new Intl.NumberFormat(document.documentElement.lang || undefined, { minimumIntegerDigits: 2, useGrouping: false });
      return `${digits.format(Math.floor(seconds / 60))}:${pad.format(seconds % 60)}`;
    }

    function pauseLeft() {
      return Math.max(0, Math.ceil((pauseEnd - Date.now()) / 1000));
    }

    function pauseBlock() {
      const left = pauseLeft();
      return left ? label("wizard.wait.countdown", { time: waitClock(left) }) : "";
    }

    function tickPausedForm() {
      clearInterval(pauseTimer);
      pauseTimer = setInterval(() => {
        if (!flow) {
          clearInterval(pauseTimer);
          return;
        }
        if (!pauseLeft()) {
          clearInterval(pauseTimer);
          const banner = container.querySelector(".wz-error-pause");
          if (banner) banner.remove();
        }
        flow.sync();
      }, 1000);
    }

    function resetPanel() {
      if (!flow || flow.node.querySelector(".sw-confirm")) return;
      let panel;
      const close = () => panel.remove();
      const confirm = () => {
        close();
        flow.destroy();
        flow = null;
        mount(loadingCard());
        api("POST", "api/wizard/reset")
          .then((next) => route(next))
          .catch(() => mount(fatalCard(label("wizard.error.action.title"), label("wizard.error.service.text"))));
      };
      panel = el("div", { class: "card wz-card wz-confirm sw-confirm", role: "alertdialog", "aria-modal": "true", "aria-label": label("wizard.reset.aria") }, [
        el("p", { class: "dlg-text" }, label("wizard.reset.text")),
        el("div", { class: "btn-stack" }, [
          el("button", { class: "btn destructive", type: "button", onclick: confirm }, label("wizard.nav.restart")),
          el("button", { class: "btn ghost", type: "button", onclick: close }, label("common.cancel")),
        ]),
      ]);
      flow.node.append(panel);
    }

    function trailing() {
      if (onCancel) {
        return el("button", { class: "wz-nav reset", type: "button", onclick: cancelAdding }, label("common.cancel"));
      }
      return el("button", { class: "wz-nav reset", type: "button", onclick: resetPanel }, label("wizard.nav.restart"));
    }

    function cancelAdding() {
      if (flow) flow.destroy();
      flow = null;
      mount(loadingCard());
      onCancel();
    }

    function connectionQuery() {
      const id = wzState && wzState.connection_id ? wzState.connection_id : "";
      return id ? `?connection=${encodeURIComponent(id)}` : "";
    }

    function connectionPath() {
      const id = wzState && wzState.connection_id ? wzState.connection_id : "";
      return `api/connections/${encodeURIComponent(id)}`;
    }

    function textInput(attrs) {
      return el("input", Object.assign({ class: "wz-input", autocomplete: "off" }, attrs));
    }

    function urlBody() {
      fields = {};
      fields.url = textInput({
        type: "text",
        name: "url",
        dir: "ltr",
        inputmode: "url",
        autocapitalize: "none",
        spellcheck: "false",
        placeholder: label("wizard.url.placeholder"),
        value: draft.url || wzState.school_url || "",
        "aria-label": label("wizard.url.label"),
      });
      fields.url.addEventListener("input", () => {
        draft.url = fields.url.value;
        flow.sync();
      });
      return [
        el("p", { class: "wz-sub" }, label("wizard.url.text")),
        errorBanner(),
        reportBlock(),
        languageRow(() => flow.render()),
        el("label", { class: "wz-label" }, label("wizard.url.label")),
        fields.url,
      ];
    }

    function loginBody() {
      fields = {};
      fields.username = textInput({
        type: "text",
        name: "username",
        dir: "ltr",
        autocomplete: "username",
        autocapitalize: "none",
        spellcheck: "false",
        placeholder: label("wizard.login.username.placeholder"),
        value: draft.username || wzState.username || "",
        "aria-label": label("wizard.login.username.label"),
      });
      fields.password = textInput({
        type: "password",
        name: "password",
        autocomplete: "current-password",
        placeholder: label("common.password"),
        "aria-label": label("common.password"),
      });
      fields.username.addEventListener("input", () => {
        draft.username = fields.username.value;
        flow.sync();
      });
      fields.password.addEventListener("input", () => flow.sync());
      return [
        el("p", { class: "wz-sub" }, label("wizard.login.text")),
        errorBanner(),
        reportBlock(),
        el("label", { class: "wz-label" }, label("wizard.login.username.label")),
        fields.username,
        el("label", { class: "wz-label" }, label("common.password")),
        fields.password,
        el("div", { class: "wz-lock" }, [el("span", { class: "wz-lock-icon", "aria-hidden": "true", html: window.RanzenpostDom.iconSvg("lock", 16) }), label("wizard.login.privacy")]),
      ];
    }

    function setupPhase() {
      if (!wzState.needs_2fa_setup) return "";
      const phase = wzState.twofactor_setup;
      return phase === "code" || phase === "uncertain" ? phase : "start";
    }

    function setupKeyText(secret) {
      return String(secret || "").replace(/(.{4})(?=.)/g, "$1 ");
    }

    function setupQr(uri) {
      if (!uri || typeof window.qrMatrix !== "function") return null;
      const matrix = window.qrMatrix(uri);
      if (!matrix) return null;
      const span = window.qrCanvasSize(matrix);
      const markup = `<svg viewBox="0 0 ${span} ${span}" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><rect width="${span}" height="${span}" fill="#ffffff"/><path d="${window.qrPathData(matrix)}" fill="#101917"/></svg>`;
      return el("div", { class: "wz-qr" }, [
        el("div", { class: "cal-qr-frame", role: "img", "aria-label": label("wizard.setup.qr.alt"), html: markup }),
      ]);
    }

    function setupBody() {
      fields = {};
      const phase = setupPhase();
      if (phase === "uncertain") {
        return [el("p", { class: "wz-sub" }, label("wizard.setup.uncertain.text")), errorBanner(), reportBlock()];
      }
      if (phase !== "code") {
        return [el("p", { class: "wz-sub" }, label("wizard.setup.start.text")), errorBanner(), reportBlock()];
      }
      const key = wzState.setup_key || {};
      fields.code = textInput({
        class: "wz-input wz-code",
        type: "text",
        name: "code",
        inputmode: "numeric",
        pattern: "[0-9]*",
        maxlength: "6",
        autocomplete: "one-time-code",
        placeholder: label("wizard.connect.code.placeholder"),
        "aria-label": label("wizard.connect.code.aria"),
      });
      fields.code.addEventListener("input", () => flow.sync());
      return [
        el("p", { class: "wz-sub" }, label("wizard.setup.code.text")),
        errorBanner(),
        reportBlock(),
        setupQr(key.uri),
        el("div", { class: "wz-label" }, label("wizard.setup.key.label")),
        el("p", { class: "wz-key", dir: "ltr" }, setupKeyText(key.secret)),
        el("label", { class: "wz-label" }, label("wizard.connect.code.label")),
        fields.code,
        el("div", { class: "wz-hint-line" }, label("wizard.setup.code.hint")),
      ];
    }

    function setupStep() {
      const phase = setupPhase();
      const steps = {
        start: { next: "wizard.setup.start.button", send: () => post("api/wizard/twofactor/start") },
        code: { next: "wizard.setup.code.submit", send: () => post("api/wizard/twofactor/confirm", { code: fields.code.value.trim() }) },
        uncertain: { next: "wizard.setup.check.button", send: () => post("api/wizard/twofactor/check") },
      };
      const chosen = steps[phase];
      return {
        question: label("wizard.setup.title"),
        body: setupBody,
        hint: "",
        block: () => {
          if (pauseLeft()) return pauseBlock();
          if (phase === "code" && !(fields.code && fields.code.value.trim())) return need("wizard.connect.code.label");
          return "";
        },
        blockFocus: () => fields.code,
        nextLabel: label(chosen.next),
        busyLabel: label("common.pleaseWait"),
        onNext: chosen.send,
      };
    }

    function staleNotice() {
      const count = Number(wzState.stale_tokens) || 0;
      if ((Number(wzState.stale_removable) || 0) >= count) return countLabel("wizard.connect.staleTokens", count);
      return countLabel("wizard.connect.staleKept", count);
    }

    function sideButton(key, path) {
      const button = el("button", { class: "wz-skip", type: "button" }, label(key));
      button.addEventListener("click", () => {
        button.disabled = true;
        button.textContent = label("common.pleaseWait");
        post(path).catch(() => mount(fatalCard(label("wizard.error.action.title"), label("wizard.error.service.text"))));
      });
      return button;
    }

    function removalPanel(text, send, button, status, count) {
      if (!flow || flow.node.querySelector(".sw-confirm")) return;
      let panel;
      const close = () => panel.remove();
      const confirm = () => {
        close();
        for (const other of flow.node.querySelectorAll(".wz-stale button")) other.disabled = true;
        status.textContent = countLabel("wizard.stale.busy", removalMinutes(count));
        send()
          .then((next) => route(next))
          .catch(() => {
            for (const other of flow.node.querySelectorAll(".wz-stale button")) other.disabled = false;
            status.textContent = label("wizard.error.service.text");
          });
      };
      panel = el("div", { class: "card wz-card wz-confirm sw-confirm", role: "alertdialog", "aria-modal": "true", "aria-label": button.getAttribute("aria-label") || button.textContent }, [
        el("p", { class: "dlg-text" }, text),
        el("div", { class: "btn-stack" }, [
          el("button", { class: "btn destructive", type: "button", onclick: confirm }, label("wizard.stale.removeConfirm")),
          el("button", { class: "btn ghost", type: "button", onclick: close }, label("common.cancel")),
        ]),
      ]);
      flow.node.append(panel);
    }

    function createdDate(created) {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(String(created || ""))) return "";
      const day = new Date(`${created}T12:00:00`);
      if (Number.isNaN(day.getTime())) return "";
      return new Intl.DateTimeFormat(document.documentElement.lang || undefined, { dateStyle: "medium" }).format(day);
    }

    function removalError() {
      const err = wzState.error;
      if (!err || err.code === "child_unknown") return null;
      const paused = err.code === "paused";
      if (paused && !pauseLeft()) return null;
      const text = errorText(err);
      return text ? el("div", { class: paused ? "wz-error wz-error-pause" : "wz-error", role: "alert" }, text) : null;
    }

    function ownEntry(status) {
      const uuids = Array.isArray(wzState.stale_uuids) ? wzState.stale_uuids : [];
      if (!uuids.length) return [];
      const button = el("button", { class: "wz-skip", type: "button" }, label("wizard.stale.own.remove"));
      const send = () => api("POST", "api/wizard/stale-tokens/remove");
      button.addEventListener("click", () => removalPanel(label("wizard.stale.own.confirm"), send, button, status, uuids.length));
      return [el("div", { class: "wz-warn" }, label("wizard.stale.own.text")), button];
    }

    function otherEntry(token, status) {
      const name = String(token.name || "");
      const date = createdDate(token.created);
      const button = el("button", {
        class: "wz-skip wz-token-remove",
        type: "button",
        "aria-label": label("wizard.stale.other.removeAria", { name }),
      }, label("wizard.stale.removeConfirm"));
      const text = date
        ? label("wizard.stale.other.confirmDated", { name, date })
        : label("wizard.stale.other.confirm", { name });
      const send = () => api("POST", "api/wizard/other-tokens/remove", { uuid: token.uuid, confirmed: true });
      button.addEventListener("click", () => removalPanel(text, send, button, status, 1));
      return el("li", { class: "wz-token" }, [
        el("span", { class: "wz-token-text" }, [
          el("span", { class: "wz-token-name", dir: "ltr" }, name),
          date ? el("span", { class: "wz-token-date" }, label("wizard.stale.other.created", { date })) : null,
        ]),
        button,
      ]);
    }

    function otherEntries(status) {
      const tokens = (Array.isArray(wzState.other_tokens) ? wzState.other_tokens : []).filter((token) => token && token.uuid);
      if (!tokens.length) return [];
      return [
        el("p", { class: "wz-hint-line wz-token-intro" }, countLabel("wizard.stale.other.text", tokens.length)),
        el("ul", { class: "wz-tokens" }, tokens.map((token) => otherEntry(token, status))),
      ];
    }

    function staleBlock() {
      const removed = Number(wzState.stale_removed) || 0;
      const done = removed ? el("div", { class: "wz-good", role: "status" }, countLabel("wizard.stale.done", removed)) : null;
      const status = el("p", { class: "wz-hint-line", role: "status" });
      const own = ownEntry(status);
      const others = otherEntries(status);
      if (!own.length && !others.length) return done;
      return el("div", { class: "wz-stale" }, [done, ...own, ...others, removalError(), status]);
    }

    function connectBody() {
      fields = {};
      const second = !!wzState.awaiting_confirm;
      fields.code = textInput({
        class: "wz-input wz-code",
        type: "text",
        name: "code",
        inputmode: "numeric",
        pattern: "[0-9]*",
        maxlength: "6",
        autocomplete: "one-time-code",
        placeholder: label("wizard.connect.code.placeholder"),
        "aria-label": label("wizard.connect.code.aria"),
      });
      fields.code.addEventListener("input", () => flow.sync());
      const introKey = second ? "wizard.connect.second.text" : "wizard.connect.text";
      const setUp = !second && wzState.twofactor_setup === "done";
      return [
        setUp ? el("div", { class: "wz-good", role: "status" }, label("wizard.setup.done")) : null,
        el("p", { class: "wz-sub" }, label(introKey)),
        second && wzState.stale_tokens ? el("div", { class: "wz-warn" }, staleNotice()) : null,
        errorBanner(),
        reportBlock(),
        !second && wzState.registration_unconfirmed ? sideButton("wizard.registration.check", "api/wizard/registration/check") : null,
        el("label", { class: "wz-label" }, label(second ? "wizard.connect.code.labelNext" : "wizard.connect.code.label")),
        fields.code,
        el("div", { class: "wz-hint-line" }, label(second ? "wizard.connect.hintNext" : "wizard.connect.hint")),
      ];
    }

    function moduleOn(name) {
      return !modules || modules[name] !== false;
    }

    function childlessTextKey() {
      if (modules && !Object.values(modules).some(Boolean)) return "modules.empty.text";
      if (!moduleOn("timetable") && !moduleOn("absences")) return "wizard.child.none.modules";
      return "wizard.child.none.text";
    }

    function ownProfileOnly() {
      return children.list.length > 0 && children.list.every((child) => child.own_profile === true);
    }

    function childlessTitleKey() {
      return childlessTextKey() === "wizard.child.none.text" ? "wizard.child.none.title" : "wizard.child.none.modulesTitle";
    }

    function childrenFailureText() {
      const failure = children.failure || {};
      if (failure.message_key) return label(failure.message_key, failure.message_vars);
      return label("wizard.child.failed.title");
    }

    function childBody() {
      const stale = staleBlock();
      return stale ? [stale].concat(childListBody()) : childListBody();
    }

    function childListBody() {
      if (children.status === "loading") return [el("p", { class: "wz-sub" }, label("common.loading"))];
      if (children.status === "error") {
        return [
          el("div", { class: "wz-error", role: "alert" }, label("wizard.error.service.text")),
          el("button", { class: "wz-skip", type: "button", onclick: loadChildren }, label("common.reload")),
        ];
      }
      if (children.status === "failed") {
        return [
          el("div", { class: "wz-error", role: "alert" }, childrenFailureText()),
          el("p", { class: "wz-sub" }, label("wizard.child.failed.text")),
          el("button", { class: "wz-skip", type: "button", onclick: loadChildren }, label("common.reload")),
        ];
      }
      if (!children.list.length) {
        return [
          el("p", { class: "wz-sub" }, label(childlessTextKey())),
          el("button", { class: "wz-skip", type: "button", onclick: loadChildren }, label("common.reload")),
        ];
      }
      const list = el("div", { class: "wz-children" });
      for (const child of children.list) {
        const initial = (child.name || "?").trim().charAt(0).toUpperCase();
        const name = child.class_name
          ? label("child.nameWithClass", { name: child.name, class: child.class_name })
          : child.name || child.child_id;
        const button = el("button", {
          class: "wz-child",
          type: "button",
          "aria-pressed": String(children.picked === child.child_id),
          onclick: () => {
            children.picked = child.child_id;
            flow.render();
          },
        }, [el("span", { class: "wz-child-avatar" }, initial), el("span", { class: "wz-child-name" }, name)]);
        list.append(button);
      }
      return [list];
    }

    function phoneRow(entry) {
      const description = textInput({
        type: "text",
        placeholder: label("common.phone.label"),
        value: (entry && entry.label) || "",
        "aria-label": label("common.phone.label"),
      });
      const number = textInput({
        class: "wz-input wz-phone-number",
        type: "tel",
        inputmode: "tel",
        autocomplete: "tel",
        placeholder: label("common.phone.number"),
        value: (entry && entry.number) || "",
        "aria-label": label("common.phone.number"),
      });
      const remove = el("button", { class: "wz-phone-remove", type: "button", "aria-label": label("common.phone.remove") }, "✕");
      return { node: el("div", { class: "wz-phone-row" }, [description, remove, number]), label: description, number, remove };
    }

    function holidayRegionRow() {
      const select = el("select", { class: "wz-input wz-language", "aria-label": label("holidays.settings.label") });
      select.append(el("option", { value: "" }, label("holidays.settings.off")));
      for (const region of school.regions) select.append(el("option", { value: region.code }, label(region.name_key)));
      const suggestion = school.suggestion;
      const suggested = !school.region && suggestion && suggestion.confidence === "high" ? suggestion.region || "" : "";
      select.value = school.region || suggested || "";
      school.select = select;
      const hints = suggested && suggestion.origin_key
        ? [label(suggestion.origin_key), label("holidays.suggestion.confirm")]
        : [label("holidays.wizard.hint")];
      const node = el("div", { class: "wz-holiday-row" }, [
        el("label", { class: "wz-language-row" }, [el("span", { class: "wz-label" }, label("holidays.wizard.title")), select]),
      ]);
      for (const hint of hints) node.append(el("div", { class: "wz-hint-line" }, hint));
      return node;
    }

    function phonesBody() {
      if (school.status === "loading") return [el("p", { class: "wz-sub" }, label("common.loading"))];
      if (school.status === "error") {
        return [
          el("div", { class: "wz-error", role: "alert" }, label("wizard.phones.loadError")),
          el("button", { class: "wz-skip", type: "button", onclick: loadSchool }, label("common.reload")),
          el("button", { class: "wz-skip", type: "button", onclick: finishPhones }, label("common.skip")),
        ];
      }
      const typed = school.typed;
      school.typed = null;
      school.rows = [];
      const list = el("div", { class: "wz-phones" });
      const addRow = (entry) => {
        const row = phoneRow(entry);
        row.remove.addEventListener("click", () => {
          const index = school.rows.indexOf(row);
          if (index < 0) return;
          school.rows.splice(index, 1);
          row.node.remove();
          if (!school.rows.length) addRow(null);
        });
        school.rows.push(row);
        list.append(row.node);
        return row;
      };
      const stored = (typed || school.phones).filter((entry) => entry && (entry.label || entry.number));
      if (stored.length) stored.forEach((entry) => addRow(entry));
      else addRow(null);
      const add = el("button", { class: "wz-phone-add", type: "button" }, label("wizard.phones.add"));
      add.addEventListener("click", () => addRow(null).label.focus());
      return [
        el("p", { class: "wz-sub" }, label("wizard.school.text")),
        el("div", { class: "wz-label" }, label("wizard.school.phones")),
        list,
        add,
        el("div", { class: "wz-hint-line" }, label("wizard.phones.example")),
        holidayRegionRow(),
        el("button", { class: "wz-skip", type: "button", onclick: finishPhones }, label("common.skip")),
      ];
    }

    function post(path, body) {
      return api("POST", path, body).then((next) => {
        route(next);
        return {};
      });
    }

    function stepFor(id) {
      if (id === "url") {
        return {
          question: label("wizard.url.title"),
          body: urlBody,
          block: () => (fields.url && fields.url.value.trim() ? "" : need("wizard.url.label")),
          blockFocus: () => fields.url,
          nextLabel: label("common.next"),
          busyLabel: label("common.pleaseWait"),
          onNext: () => post("api/wizard/url", { url: fields.url.value.trim() }),
        };
      }
      if (id === "login") {
        return {
          question: label("wizard.login.title"),
          body: loginBody,
          block: () => {
            if (pauseLeft()) return pauseBlock();
            if (!fields.username || !fields.username.value.trim()) return need("wizard.login.username.label");
            if (!fields.password || !fields.password.value) return need("common.password");
            return "";
          },
          blockFocus: () => (fields.username && !fields.username.value.trim() ? fields.username : fields.password),
          nextLabel: label("wizard.login.submit"),
          busyLabel: label("common.pleaseWait"),
          onNext: () =>
            post("api/wizard/login", {
              username: fields.username.value.trim(),
              password: fields.password.value,
            }),
        };
      }
      if (id === "connect" && setupPhase()) return setupStep();
      if (id === "connect") {
        const second = !!wzState.awaiting_confirm;
        return {
          question: label(second ? "wizard.connect.second.title" : "wizard.connect.title"),
          body: connectBody,
          hint: wzState.twofactor_setup === "done" ? "" : label("wizard.connect.privacy"),
          block: () => pauseBlock() || (fields.code && fields.code.value.trim() ? "" : need("wizard.connect.code.label")),
          blockFocus: () => fields.code,
          nextLabel: label(second ? "wizard.connect.finish" : "common.next"),
          busyLabel: label("common.pleaseWait"),
          onNext: () => post("api/wizard/connect", { code: fields.code.value.trim() }),
        };
      }
      if (id === "child") {
        const failed = children.status === "failed";
        const empty = children.status === "ready" && !children.list.length;
        const without = empty || failed;
        return {
          list: true,
          scroll: true,
          question: label(
            failed ? "wizard.child.failed.title" : empty ? childlessTitleKey() : "wizard.child.title"
          ),
          body: childBody,
          hint: without ? "" : label(ownProfileOnly() ? "wizard.child.own.text" : "wizard.child.text"),
          block: () => {
            if (without || children.status !== "ready") return "";
            return children.picked ? "" : need("wizard.child.title");
          },
          nextLabel: label(without ? "wizard.child.none.finish" : "common.next"),
          busyLabel: label("common.pleaseWait"),
          onNext: () => {
            if (without) return post("api/wizard/skip-child");
            const child = children.list.find((entry) => entry.child_id === children.picked);
            if (!child) return false;
            return post("api/wizard/child", {
              child_id: child.child_id,
              name: child.name || "",
              class_name: child.class_name || "",
            });
          },
        };
      }
      return {
        scroll: true,
        question: label("wizard.school.title"),
        body: phonesBody,
        nextLabel: label("wizard.phones.save"),
        busyLabel: label("common.saving"),
        onNext: saveSchool,
      };
    }

    function saveSchool() {
      if (school.status !== "ready") {
        finishPhones();
        return Promise.resolve({});
      }
      return api("POST", connectionPath(), {
        phones: school.rows
          .map((row) => ({ label: row.label.value.trim(), number: row.number.value.trim() }))
          .filter((entry) => entry.number),
        holiday_region: school.select ? school.select.value : "",
      })
        .then(() => {
          finishPhones();
          return {};
        })
        .catch(() => label("wizard.phones.saveError"));
    }

    function finishPhones() {
      phonesDone = true;
      if (flow) flow.destroy();
      flow = null;
      onDone();
    }

    function refresh() {
      if (!flow) return;
      if (flow.node.parentNode !== container) mount(flow.node);
      flow.render();
    }

    function ensureFlow(step) {
      if (!flow) {
        flow = window.StepFlow.create({
          text: (name, vars) => (WIZARD_TEXTS[name] ? label(WIZARD_TEXTS[name], vars) : ""),
          steps: () => stepList(wzState),
          step: stepFor,
          title: () => label("wizard.title"),
          trailing,
          hideBack: (id) => id === "url",
          onBack: (id) => {
            if (id === "url") return true;
            if (id === "phones") {
              rescueTypedPhones();
              wzState = Object.assign({}, wzState, { step: "child" });
              ensureFlow("child");
              loadChildren();
              return true;
            }
            mount(loadingCard());
            flow.destroy();
            flow = null;
            api("POST", "api/wizard/back")
              .then((next) => route(next))
              .catch(() => mount(fatalCard(label("wizard.error.action.title"), label("wizard.error.service.text"))));
            return true;
          },
        });
      }
      if (flow.node.parentNode !== container) mount(flow.node);
      if (flow.current() !== step) flow.go(step);
      else flow.render();
    }

    function rescueTypedPhones() {
      if (!school.rows || !school.rows.length) return;
      school.typed = school.rows.map((row) => ({
        label: row.label.value.trim(),
        number: row.number.value.trim(),
      }));
    }

    function loadChildren() {
      children = { status: "loading", list: [], picked: children.picked };
      refresh();
      api("GET", `api/children${connectionQuery()}`)
        .then((list) => {
          if (!Array.isArray(list)) {
            children = { status: "failed", list: [], picked: "", failure: list || {} };
            refresh();
            return;
          }
          const keep = list.some((entry) => entry.child_id === children.picked) ? children.picked : "";
          children = { status: "ready", list, picked: keep || (list.length === 1 ? list[0].child_id : "") };
          refresh();
          if (!list.length) return loadModules();
          return undefined;
        })
        .catch(() => {
          children = { status: "error", list: [], picked: children.picked };
          refresh();
        });
    }

    function loadModules() {
      return api("GET", `api/modules${connectionQuery()}`)
        .then((registry) => {
          modules = registry && registry.modules && typeof registry.modules === "object" ? registry.modules : null;
          refresh();
        })
        .catch(() => {
          modules = null;
        });
    }

    function loadSchool() {
      school = Object.assign({}, school, { status: "loading" });
      refresh();
      api("GET", connectionPath())
        .then(async (config) => {
          const regions = await api("GET", "api/holidays/regions")
            .then((data) => (data && data.regions) || [])
            .catch(() => []);
          const suggestion = await api("GET", `api/holidays/region-suggestion${connectionQuery()}`).catch(() => null);
          school = {
            status: "ready",
            phones: config && Array.isArray(config.phones) ? config.phones : [],
            regions,
            region: (config && config.holiday_region) || "",
            suggestion,
            rows: [],
            select: null,
            typed: school.typed,
          };
          refresh();
        })
        .catch(() => {
          school = Object.assign({}, school, { status: "error" });
          refresh();
        });
    }

    function route(state) {
      if (!state) {
        finishPhones();
        return;
      }
      if (state !== wzState) pauseEnd = state.retry_in ? Date.now() + Number(state.retry_in) * 1000 : 0;
      wzState = state;
      if (state.step === "done") {
        if (phonesDone) {
          finishPhones();
          return;
        }
        ensureFlow("phones");
        if (school.status === "idle" || school.status === "error") loadSchool();
        return;
      }
      ensureFlow(state.step === "child" ? "child" : state.step);
      if (state.step === "child" && children.status !== "ready") loadChildren();
      if (pauseLeft()) tickPausedForm();
    }

    async function load() {
      mount(loadingCard());
      try {
        route(await api("GET", "api/wizard"));
      } catch (e) {
        mount(fatalCard(label("wizard.error.load.title"), label("wizard.error.load.text")));
      }
    }

    load();
  }

  window.renderWizard = renderWizard;
})();
