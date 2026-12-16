import fs from "node:fs";
import path from "node:path";
import { describe, expect, test } from "vitest";
import { evalWith, loadApp } from "./loadApp.js";

const FAMILY = "a1b2c3d4";
const ACCOUNT = "b2c3d4e5";
const CONNECTIONS = [
  { id: FAMILY, school_url: "https://one.example", school_name: "School One", setup_complete: true, phones: [], period_times: {} },
  { id: ACCOUNT, school_url: "https://two.example", school_name: "School Two", setup_complete: true, phones: [], period_times: {} },
];
const CHILD = { key: `${FAMILY}:5`, child_id: "5", connection_id: FAMILY, name: "Kim Muster", class_name: "5A" };
const SIBLING = { key: `${FAMILY}:6`, child_id: "6", connection_id: FAMILY, name: "Robin Muster", class_name: "3B" };
const OWN = { key: `${ACCOUNT}:own:640001`, child_id: "own:640001", connection_id: ACCOUNT, name: "Noa Beispiel", class_name: "6B", own_profile: true };
const LANGUAGES = ["de", "en", "ar", "tr", "ru", "uk"];
const KEYS = ["api.ownProfile.refused", "schools.children.own", "wizard.child.own.text"];

function seed(window, children, connections, modules = {}) {
  evalWith(window, `
    state.config = { connections: testArgs[1], language: "de", notify_services: [], holiday_region: "NI" };
    state.children = testArgs[0];
    state.childrenRead = true;
    state.childrenFailure = null;
    state.childId = testArgs[0].length ? testArgs[0][0].key : null;
    state.schools = testArgs[1].map((entry) => ({ id: entry.id, name: entry.school_name, status: "ok", setup_complete: true, children_state: "listed" }));
    state.loadedAt = {};
    state.modules = applyModules({ modules: testArgs[2] });
  `, children, connections, modules);
}

function flush() {
  return new Promise((resolve) => setImmediate(resolve));
}

describe("the own profile of an account without a linked child", () => {
  test("alone it adds the timetable and takes nothing of the account away", () => {
    const { window } = loadApp();
    seed(window, [], [CONNECTIONS[1]], { calendar: true });
    const before = window.eval("({ views: visibleViews().map((item) => item.key), blocks: enabledOverviewBlocks().map((block) => block.key), school: calendarSchoolWithoutChild('b2c3d4e5'), id: absenceSchoolId() })");
    seed(window, [OWN], [CONNECTIONS[1]], { calendar: true });
    const after = window.eval("({ views: visibleViews().map((item) => item.key), blocks: enabledOverviewBlocks().map((block) => block.key), school: calendarSchoolWithoutChild('b2c3d4e5'), id: absenceSchoolId() })");
    expect(before.blocks).toContain("letters");
    expect(after.views).toEqual(expect.arrayContaining([...before.views, "timetable"]));
    expect(after.blocks).toEqual(expect.arrayContaining([...before.blocks, "today", "changes"]));
    expect(after.school).toBe(before.school);
    expect(after.id).toBe(before.id);
    expect(window.eval("viewAvailable('timetable')")).toBe(true);
    expect(window.eval("viewAvailable('absence')")).toBe(false);
    const offered = window.eval("offeredBlocks('overview').map((block) => block.key)");
    for (const key of ["today", "next_lesson", "week", "changes", "noticeboard", "letters"]) expect(offered).toContain(key);
    expect(offered).not.toContain("absences");
    expect(evalWith(window, "absenceOfChild({ student_id: null }, testArgs[0], testArgs[1])", OWN.key, ACCOUNT)).toBe(false);
    expect(window.eval("schoolChildrenValue(testArgs[0])".replace("testArgs[0]", JSON.stringify(ACCOUNT))).textContent).toBe("Eigener Stundenplan");
  });

  test("its calendar subscription offers no absences even when another account has them", () => {
    const { window } = loadApp();
    seed(window, [CHILD, OWN], CONNECTIONS);
    const offered = (key) => evalWith(window, "calendarComponents({ childId: testArgs[0], components: [] })", key);
    expect(offered(CHILD.key)).toContain("absences");
    expect(offered(OWN.key)).not.toContain("absences");
    expect(offered(OWN.key)).toEqual(expect.arrayContaining(["timetable", "marks", "own_entries"]));
  });

  test("the absence page of a mixed household stays with the linked children", async () => {
    const { window } = loadApp();
    seed(window, [CHILD, SIBLING, OWN], CONNECTIONS);
    const asked = [];
    window.fetch = (url) => {
      asked.push(String(url));
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ entries: [], children: [{ id: "5", name: "Kim" }] }) });
    };
    evalWith(window, "state.childId = testArgs[0]; state.view = 'absence'; state.absence = null;", OWN.key);
    expect(window.eval("absenceSchoolId()")).toBe(FAMILY);
    const view = window.eval("absenceView()");
    expect([...view.querySelectorAll(".child-pills .chip")].map((chip) => chip.textContent)).toHaveLength(2);
    expect(view.querySelector(".child-pills [aria-pressed=true]").textContent).toContain("Kim");
    await flush();
    await window.eval("loadAbsences()");
    expect(asked.filter((url) => url.includes("api/absences")).every((url) => url.endsWith(FAMILY))).toBe(true);
  });

  test("the setup explains why the account itself is listed", async () => {
    const { window, document } = loadApp();
    let sent = null;
    const answer = (body) => Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
    window.fetch = (url, options) => {
      if (String(url).endsWith("api/wizard/child")) {
        sent = JSON.parse(options.body);
        return answer({ step: "done" });
      }
      if (String(url).includes("api/children")) return answer([OWN]);
      if (String(url).includes("api/wizard")) return answer({ step: "child", has_2fa: false });
      return answer({});
    };
    const app = document.getElementById("app");
    window.renderWizard(app, () => {});
    await flush();
    await flush();
    expect(app.textContent).toContain("Das Konto erscheint deshalb als eigenes Profil");
    expect(app.querySelector(".wz-child[aria-pressed=true]").textContent).toContain("Noa Beispiel");
    app.querySelector("button.sw-next").click();
    await flush();
    expect(sent.child_id).toBe(OWN.child_id);
  });

  test("does not change the name of a linked child with the same first name", () => {
    const { window } = loadApp();
    const twin = { ...OWN, name: "Kim Muster" };
    const suffix = (child) => evalWith(window, "childSchoolSuffix(state.children.find((item) => item.key === testArgs[0]))", child.key);
    seed(window, [CHILD, twin], CONNECTIONS);
    expect(suffix(CHILD)).toBe("");
    expect(suffix(twin)).not.toBe("");
  });

  test("every language has its own words", () => {
    const bundles = LANGUAGES.map((language) => JSON.parse(fs.readFileSync(path.resolve(__dirname, `../i18n/${language}.json`), "utf8")));
    for (const key of KEYS) expect(new Set(bundles.map((bundle) => bundle[key])).size).toBe(LANGUAGES.length);
  });
});

describe("a household with linked children", () => {
  test("keeps its texts, pills and absence school", () => {
    const { window } = loadApp();
    seed(window, [CHILD, SIBLING], [CONNECTIONS[0]]);
    expect(window.eval("absenceSchoolId()")).toBe(FAMILY);
    expect(evalWith(window, "schoolChildrenValue(testArgs[0])", FAMILY).textContent).toBe("2 Profile");
    expect(evalWith(window, "linkedChildren().length")).toBe(2);
  });
});
