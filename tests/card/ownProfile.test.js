import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { makeHass } from "./fakeHass.js";
import { freezeClock, loadCard, mountCard, texts } from "./loadCard.js";

const BLOCKS = ["today", "week", "changes", "letters", "noticeboard", "absences"];

let CardClass;

beforeEach(async () => {
  freezeClock();
  CardClass = await loadCard();
});

afterEach(() => {
  vi.useRealTimers();
});

function shownBlocks(root) {
  return [...root.querySelectorAll(".block")].map((node) => node.dataset.block);
}

function member(card, name) {
  return [...card.shadowRoot.querySelectorAll(".member, .tt-child")].find((node) => node.querySelector(".who")?.textContent === name);
}

function withoutSchoolLetters(hass, school) {
  const listing = hass.callWS;
  hass.callWS = async (message) => {
    const answer = await listing(message);
    return message.type === "config/entity_registry/list" ? answer.filter((entry) => !entry.unique_id.endsWith(`school_${school}_unread_letters`)) : answer;
  };
  return hass;
}

describe("the own profile of an account without a linked child", () => {
  it("shows its timetable and still the noticeboard of the school", async () => {
    const card = await mountCard({ blocks: BLOCKS }, withoutSchoolLetters(makeHass({ ownProfile: true }), "a1b2c3d4"));
    expect(shownBlocks(card.shadowRoot)).toEqual(["today", "week", "changes", "noticeboard"]);
    expect(texts(card.shadowRoot, '.block[data-block="noticeboard"] .row-title')).toEqual(["Lost and found"]);
    expect(card.shadowRoot.querySelector('.block[data-block="noticeboard"] .tag')).toBeNull();
  });

  it("keeps the noticeboard when the profile is chosen by name", async () => {
    const card = await mountCard({ blocks: BLOCKS, children: ["noa"] }, withoutSchoolLetters(makeHass({ ownProfile: true }), "a1b2c3d4"));
    expect(shownBlocks(card.shadowRoot)).toContain("noticeboard");
    expect(card.shadowRoot.querySelector(".card-note")).toBeNull();
  });

  it("keeps the letters of the school next to the timetable", async () => {
    const card = await mountCard({ blocks: BLOCKS }, makeHass({ ownProfile: true }));
    expect(shownBlocks(card.shadowRoot)).toEqual(["today", "week", "changes", "letters", "noticeboard"]);
    expect(texts(card.shadowRoot, '.block[data-block="letters"] .row-title')).toEqual(["Field trip", "Photo day"]);
  });

  it.each(["today", "week", "family"])("keeps the school blocks of an old %s card", async (view) => {
    const card = await mountCard({ view, child: "kim" }, makeHass({ ownProfile: true }));
    expect(shownBlocks(card.shadowRoot)).toEqual(expect.arrayContaining(["letters", "noticeboard", "holidays", "today"]));
  });

  it("gets no absences and no letter count next to linked children", async () => {
    const hass = () => withoutSchoolLetters(makeHass({ ownProfile: true, twoSchools: true }), "b2c3d4e5");
    const card = await mountCard({ blocks: BLOCKS }, hass());
    expect(shownBlocks(member(card, "Alex"))).toContain("today");
    expect(shownBlocks(member(card, "Noa"))).toEqual(["today", "week", "changes"]);
    expect(card.shadowRoot.querySelector('.block[data-block="letters"]').textContent).toContain("Field trip");

    const family = await mountCard({ view: "family" }, hass());
    expect(member(family, "Noa").querySelectorAll(".counts .count")).toHaveLength(1);
    expect(member(family, "Alex").querySelectorAll(".counts .count")).toHaveLength(3);
  });

  it("can be picked in the editor and is suggested with timetable blocks", async () => {
    expect(await CardClass.getStubConfig(makeHass({ ownProfile: true }))).toEqual({ blocks: ["today", "next_day"], children: ["noa"] });
  });

  it("with the first name of a linked child is the only one that gets the school added", async () => {
    const hass = () => makeHass({ ownProfile: true, twoSchools: true, ownNamed: { name: "Alex", slug: "alex" } });
    const card = await mountCard({ blocks: ["today"] }, hass());
    const names = [...card.shadowRoot.querySelectorAll(".member .who")].map((node) => node.textContent);
    expect(names.sort()).toEqual(["Alex", "Alex (Other School)"]);
    const chosen = async (reference) => {
      const one = await mountCard({ view: "family", children: [reference] }, hass());
      return [...one.shadowRoot.querySelectorAll(".tt-child")].map((node) => node.dataset.child);
    };
    expect(await chosen("alex")).toEqual(["a1b2c3d4:child-1"]);
    expect(await chosen("Alex (Other School)")).toEqual(["b2c3d4e5:own:640001"]);
  });
});
