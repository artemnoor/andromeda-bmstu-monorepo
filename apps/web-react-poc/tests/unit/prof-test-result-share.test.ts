import { afterEach, describe, expect, it, vi } from "vitest";
import type { CatalogProgram } from "@/features/catalog/model";
import type { CareerTestAnswers, RankedCareerProfile, SubjectCategory } from "@/features/prof-test/model";
import { NO_ACTIVITY, NO_AVOID } from "@/features/prof-test/model";
import {
  MAX_RESULT_SNAPSHOT_BYTES,
  RESULT_TOKEN_PATTERN,
  ResultShareError,
  buildResultSnapshot,
  canCreateResultLink,
  createResultToken,
  getOrCreateResultToken,
  isResultSnapshot,
  readResultFragment,
  resetResultToken,
  resolveProfTestResult,
  resultAnswersSignature,
  resultLink,
  saveProfTestResult,
  snapshotByteLength,
} from "@/features/prof-test/result-share";

const release = "release:prof-qr:2026";
const categories: readonly SubjectCategory[] = [
  { code: "03", name: "Математика", definition: "", ordinal: 1 },
  { code: "04", name: "Физика", definition: "", ordinal: 2 },
];
const answers: CareerTestAnswers = {
  interests: ["03"],
  activity: NO_ACTIVITY,
  avoid: [NO_AVOID],
  comparisons: [{ left: "03", right: "04", value: 2 }],
};

function memoryStorage(): Storage {
  const values = new Map<string, string>();
  return {
    get length() { return values.size; },
    clear: () => values.clear(),
    key: (index) => [...values.keys()][index] ?? null,
    removeItem: (key) => { values.delete(key); },
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, value); },
  };
}

function rankedPrograms(count: number): RankedCareerProfile[] {
  return Array.from({ length: count }, (_, index) => {
    const program = {
      external_key: `program:${index + 1}`,
      code: `09.03.${String(index + 1).padStart(2, "0")}`,
      name: `Инженерная программа ${index + 1}`,
      directionName: "Информатика и вычислительная техника",
      departments: [{ externalKey: "department:iu9", code: "ИУ9", name: "Программное обеспечение ЭВМ" }],
      departmentCode: "ИУ9",
      departmentName: "Программное обеспечение ЭВМ",
    } as unknown as CatalogProgram;
    return {
      profile: {
        program,
        reviewRows: index % 3,
        categoryShares: new Map([["03", 0.4], ["04", 0.2]]),
        maxCategoryShares: new Map([["03", 0.5], ["04", 0.4]]),
        activityShares: {},
        maxActivityShares: {},
      },
      score: 92 - index * 0.4,
      positivePreferences: [["03", 1]],
    } as unknown as RankedCareerProfile;
  });
}

function data(count: number) {
  return {
    releaseKey: release,
    programs: rankedPrograms(count).map((item) => item.profile.program),
    categories,
    profiles: [],
    totalCurriculumRows: 0,
    classifiedRows: 0,
    assignedRows: 0,
    reviewRows: 0,
    unavailableProgramCount: 0,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("result tokens", () => {
  it("creates two independent 256-bit base64url tokens", () => {
    const first = createResultToken();
    const second = createResultToken();
    expect(first).toMatch(RESULT_TOKEN_PATTERN);
    expect(first).toHaveLength(43);
    expect(second).toMatch(RESULT_TOKEN_PATTERN);
    expect(first).not.toBe(second);
  });

  it("reuses the token for the same completion and replaces it after a retake", () => {
    const storage = memoryStorage();
    const first = getOrCreateResultToken(release, answers, storage);
    expect(getOrCreateResultToken(release, answers, storage)).toBe(first);
    expect(getOrCreateResultToken(release, { ...answers, interests: ["04"] }, storage)).not.toBe(first);
    resetResultToken(storage);
    expect(getOrCreateResultToken(release, answers, storage)).not.toBe(first);
    expect(resultAnswersSignature(release, answers)).toContain('"releaseKey"');
  });

  it("parses only a single well-formed fragment token", () => {
    const token = createResultToken();
    expect(readResultFragment("")).toEqual({ kind: "none" });
    expect(readResultFragment("#result=bad")).toEqual({ kind: "invalid" });
    expect(readResultFragment(`#result=${token}&result=${token}`)).toEqual({ kind: "invalid" });
    expect(readResultFragment(`#result=${token}`)).toEqual({ kind: "token", token });
    expect(resultLink(token, "https://andromeda.test/")).toBe(`https://andromeda.test/discover#result=${token}`);
  });

  it("mints links only over HTTPS or loopback", () => {
    expect(canCreateResultLink({ protocol: "https:", hostname: "andromeda.test" })).toBe(true);
    expect(canCreateResultLink({ protocol: "http:", hostname: "127.0.0.1" })).toBe(true);
    expect(canCreateResultLink({ protocol: "http:", hostname: "localhost" })).toBe(true);
    expect(canCreateResultLink({ protocol: "http:", hostname: "andromeda.test" })).toBe(false);
  });
});

describe("result snapshots", () => {
  it("keeps the detailed top five and a compact rest of a real-size ranking", () => {
    const snapshot = buildResultSnapshot({ data: data(130), answers, ranked: rankedPrograms(130), categories: new Map(categories.map((item) => [item.code, item])) });
    expect(snapshot.recommendations).toHaveLength(5);
    expect(snapshot.recommendations[0]?.rank).toBe(1);
    expect(snapshot.recommendations[3]?.alternative).toBe(true);
    expect(snapshot.recommendations[0]?.reasons[0]).toEqual({ code: "03", title: "Математика", share: 0.4 });
    expect(snapshot.recommendations[0]?.activityShare).toBeNull();
    expect(snapshot.otherPrograms).toHaveLength(125);
    expect(snapshot.otherPrograms[0]).toEqual({
      programKey: "program:6",
      code: "09.03.06",
      name: "Инженерная программа 6",
      score: 90,
    });
    expect(snapshot.rankedProgramCount).toBe(130);
    expect(snapshotByteLength(snapshot)).toBeLessThan(MAX_RESULT_SNAPSHOT_BYTES);
  });

  it("saves neutral completions without inventing recommendations", () => {
    const neutral = rankedPrograms(6).map((item) => ({ ...item, score: 0 }));
    const snapshot = buildResultSnapshot({ data: data(6), answers, ranked: neutral, categories: new Map(categories.map((item) => [item.code, item])) });
    expect(snapshot.recommendations).toEqual([]);
    expect(snapshot.otherPrograms).toEqual([]);
    expect(snapshot.preferences.interests).toEqual([{ code: "03", title: "Математика" }]);
    expect(isResultSnapshot(JSON.parse(JSON.stringify(snapshot)))).toBe(true);
  });

  it("rejects malformed stored payloads instead of trusting them", () => {    const snapshot = buildResultSnapshot({ data: data(6), answers, ranked: rankedPrograms(6), categories: new Map(categories.map((item) => [item.code, item])) });
    expect(isResultSnapshot(JSON.parse(JSON.stringify(snapshot)))).toBe(true);
    expect(isResultSnapshot({ ...snapshot, schemaVersion: 2 })).toBe(false);
    expect(isResultSnapshot({ ...snapshot, recommendations: [{ ...snapshot.recommendations[0], score: 101 }] })).toBe(false);
    expect(isResultSnapshot({ ...snapshot, otherPrograms: [{ programKey: "", code: "x", name: "y", score: 1 }] })).toBe(false);
  });
});

describe("result API", () => {
  it("roundtrips through the JSON endpoints without putting the token in the URL", async () => {
    const snapshot = buildResultSnapshot({ data: data(6), answers, ranked: rankedPrograms(6), categories: new Map(categories.map((item) => [item.code, item])) });
    const token = createResultToken();
    const calls: { url: string; init: RequestInit }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
      calls.push({ url, init });
      const body = JSON.parse(String(init.body)) as { token: string };
      if (String(url).endsWith("/resolve")) {
        return new Response(JSON.stringify({ snapshot }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ status: body.token === token ? "created" : "existing" }), { status: 200, headers: { "Content-Type": "application/json" } });
    }));
    await expect(saveProfTestResult(token, snapshot)).resolves.toBe("created");
    await expect(resolveProfTestResult(token)).resolves.toEqual(snapshot);
    expect(calls[0]?.url).toBe("/api/v1/prof-test/results");
    expect(calls[1]?.url).toBe("/api/v1/prof-test/results/resolve");
    expect(calls[0]?.init).toMatchObject({ method: "POST", cache: "no-store", credentials: "omit", referrerPolicy: "no-referrer" });
    expect(String(calls[0]?.init.body)).not.toContain("http");
  });

  it("maps an unknown token to a safe not-found error", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ error: { code: "result_not_found" } }), { status: 404, headers: { "Content-Type": "application/json" } })));
    await expect(resolveProfTestResult(createResultToken())).rejects.toMatchObject({ code: "result_not_found", status: 404 });
  });

  it("reports a network failure without exposing the token", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch"); }));
    const error = await resolveProfTestResult(createResultToken()).catch((value: unknown) => value);
    expect(error).toBeInstanceOf(ResultShareError);
    expect((error as ResultShareError).code).toBe("network_error");
    expect((error as Error).message).not.toMatch(/[A-Za-z0-9_-]{43}/);
  });
});
