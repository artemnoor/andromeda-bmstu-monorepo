import type { ProfTestData } from "./api";
import {
  ACTIVITY_OPTIONS,
  NO_ACTIVITY,
  NO_AVOID,
  UNKNOWN_INTEREST,
  normalizedCategoryShare,
  type CareerTestAnswers,
  type RankedCareerProfile,
  type SubjectCategory,
} from "./model";
import { categoryPresentation } from "./presentation";
import { programDepartments } from "@/features/catalog/program-identity";

export const RESULT_TOKEN_BYTES = 32;
export const RESULT_TOKEN_LENGTH = 43;
export const RESULT_TOKEN_PATTERN = /^[A-Za-z0-9_-]{43}$/;
export const RESULT_SNAPSHOT_SCHEMA_VERSION = 1;
/** Keep this in sync with `MAX_SNAPSHOT_BYTES` in the API application layer. */
export const MAX_RESULT_SNAPSHOT_BYTES = 48 * 1024;
export const RESULT_LINK_KEY = "result";
const SHARE_STORAGE_KEY = "andromeda.prof-test.result-share.v1";
const MAX_STORED_SIGNATURE_LENGTH = 4_096;

export interface ResultPreferenceItem {
  readonly code: string;
  readonly title: string;
}

export interface ResultSnapshotPreferences {
  readonly interests: readonly ResultPreferenceItem[];
  readonly activity: { readonly key: string; readonly title: string } | null;
  readonly avoid: readonly ResultPreferenceItem[];
}

export interface ResultReason {
  readonly code: string;
  readonly title: string;
  readonly share: number;
}

export interface ResultDepartment {
  readonly code: string | null;
  readonly name: string | null;
}

export interface ResultRecommendation {
  readonly rank: number;
  readonly alternative: boolean;
  readonly programKey: string;
  readonly code: string;
  readonly name: string;
  readonly directionName: string | null;
  readonly departments: readonly ResultDepartment[];
  readonly score: number;
  readonly activityShare: number | null;
  readonly reasons: readonly ResultReason[];
  readonly avoids: readonly ResultReason[];
  readonly reviewRows: number;
}

export interface ResultOtherProgram {
  readonly programKey: string;
  readonly code: string;
  readonly name: string;
  readonly score: number;
}

export interface ResultSnapshot {
  readonly schemaVersion: typeof RESULT_SNAPSHOT_SCHEMA_VERSION;
  readonly releaseKey: string;
  readonly answers: CareerTestAnswers;
  readonly preferences: ResultSnapshotPreferences;
  readonly recommendations: readonly ResultRecommendation[];
  readonly otherPrograms: readonly ResultOtherProgram[];
  readonly rankedProgramCount: number;
  readonly programCount: number;
}

export type ResultFragment =
  | { readonly kind: "none" }
  | { readonly kind: "invalid" }
  | { readonly kind: "token"; readonly token: string };

export class ResultShareError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(code: string, message: string, status = 0) {
    super(message);
    this.name = "ResultShareError";
    this.code = code;
    this.status = status;
  }
}

function sessionStorageOrNull(): Storage | null {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

function base64Url(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

/** Generate a fresh 256-bit opaque token with Web Crypto. */
export function createResultToken(cryptoSource: Crypto = globalThis.crypto): string {
  if (!cryptoSource || typeof cryptoSource.getRandomValues !== "function") {
    throw new ResultShareError("crypto_unavailable", "Web Crypto is unavailable in this browser.");
  }
  const bytes = new Uint8Array(RESULT_TOKEN_BYTES);
  cryptoSource.getRandomValues(bytes);
  return base64Url(bytes);
}

export function resultAnswersSignature(
  releaseKey: string,
  answers: CareerTestAnswers,
): string {
  return JSON.stringify({
    releaseKey,
    interests: answers.interests,
    activity: answers.activity,
    avoid: answers.avoid,
    comparisons: answers.comparisons.map(({ left, right, value }) => ({ left, right, value })),
  });
}

interface StoredShareRecord {
  readonly version: 1;
  readonly releaseKey: string;
  readonly signature: string;
  readonly token: string;
}

function readStoredShare(storage: Storage | null): StoredShareRecord | null {
  try {
    const raw = storage?.getItem(SHARE_STORAGE_KEY);
    if (!raw || raw.length > MAX_STORED_SIGNATURE_LENGTH + 1_200) return null;
    const value: unknown = JSON.parse(raw);
    if (!value || typeof value !== "object") return null;
    const record = value as Record<string, unknown>;
    if (record.version !== 1 || typeof record.releaseKey !== "string"
      || typeof record.signature !== "string" || typeof record.token !== "string"
      || record.releaseKey.length > 512 || record.signature.length > MAX_STORED_SIGNATURE_LENGTH
      || !RESULT_TOKEN_PATTERN.test(record.token)) return null;
    return { version: 1, releaseKey: record.releaseKey, signature: record.signature, token: record.token };
  } catch {
    return null;
  }
}

/**
 * Reuse one token for the same completed attempt so a network retry cannot
 * create a second link. A retake changes the answers or clears the record.
 */
export function getOrCreateResultToken(
  releaseKey: string,
  answers: CareerTestAnswers,
  storage: Storage | null = sessionStorageOrNull(),
): string {
  const signature = resultAnswersSignature(releaseKey, answers);
  const stored = readStoredShare(storage);
  if (stored && stored.releaseKey === releaseKey && stored.signature === signature) return stored.token;
  const token = createResultToken();
  try {
    storage?.setItem(SHARE_STORAGE_KEY, JSON.stringify({ version: 1, releaseKey, signature, token }));
  } catch { /* The in-memory token remains usable for this view. */ }
  return token;
}

export function resetResultToken(storage: Storage | null = sessionStorageOrNull()): void {
  try {
    storage?.removeItem(SHARE_STORAGE_KEY);
  } catch { /* Ignore unavailable storage. */ }
}

export function readResultFragment(hash: string): ResultFragment {
  if (!hash || hash === "#") return { kind: "none" };
  const raw = hash.startsWith("#") ? hash.slice(1) : hash;
  const params = new URLSearchParams(raw);
  const values = params.getAll(RESULT_LINK_KEY);
  if (values.length === 0) return { kind: "none" };
  const token = values[0];
  if (values.length !== 1 || !token || !RESULT_TOKEN_PATTERN.test(token)) return { kind: "invalid" };
  return { kind: "token", token };
}

export function resultPath(token: string): string {
  return `/discover#${RESULT_LINK_KEY}=${token}`;
}

export function resultLink(token: string, origin: string): string {
  return `${origin.replace(/\/$/, "")}${resultPath(token)}`;
}

/** Tokens are only minted over HTTPS or a loopback development origin. */
export function canCreateResultLink(
  location: Pick<Location, "protocol" | "hostname"> = window.location,
): boolean {
  const host = location.hostname.toLowerCase();
  return location.protocol === "https:"
    || host === "localhost"
    || host === "127.0.0.1"
    || host === "[::1]"
    || host === "::1";
}

function categoryTitle(categories: ReadonlyMap<string, SubjectCategory>, code: string): string {
  const category = categories.get(code);
  return category ? categoryPresentation(category).title : `Категория ${code}`;
}

function roundShare(value: number): number {
  return Math.round(value * 10_000) / 10_000;
}

export function buildResultSnapshot(input: {
  readonly data: ProfTestData;
  readonly answers: CareerTestAnswers;
  readonly ranked: readonly RankedCareerProfile[];
  readonly categories: ReadonlyMap<string, SubjectCategory>;
}): ResultSnapshot {
  const { data, answers, ranked, categories } = input;
  const hasSignal = ranked.some((item) => item.score > 0);
  const activityKey = answers.activity && answers.activity !== NO_ACTIVITY ? answers.activity : "";
  const recommendations: ResultRecommendation[] = (hasSignal ? ranked.slice(0, 5) : []).map((item, index) => {
    const { profile, score, positivePreferences } = item;
    const program = profile.program;
    const reasons = positivePreferences
      .map(([code, weight]) => ({
        code,
        weight,
        share: profile.categoryShares.get(code) ?? 0,
        contribution: weight * normalizedCategoryShare(profile, code),
      }))
      .filter((match) => match.share > 0)
      .sort((left, right) => right.contribution - left.contribution)
      .slice(0, 2)
      .map((match) => ({ code: match.code, title: categoryTitle(categories, match.code), share: roundShare(match.share) }));
    const avoids = answers.avoid
      .filter((code) => code !== NO_AVOID)
      .map((code) => ({ code, share: profile.categoryShares.get(code) ?? 0 }))
      .filter((avoid) => avoid.share > 0)
      .sort((left, right) => right.share - left.share)
      .slice(0, 2)
      .map((avoid) => ({ code: avoid.code, title: categoryTitle(categories, avoid.code), share: roundShare(avoid.share) }));
    return {
      rank: index + 1,
      alternative: index >= 3,
      programKey: program.external_key,
      code: program.code || "Код не указан",
      name: program.name || "Образовательная программа",
      directionName: program.directionName ?? null,
      departments: programDepartments(program).map((department) => ({
        code: department.code ?? null,
        name: department.name ?? null,
      })),
      score: Math.max(0, Math.min(100, Math.round(score))),
      activityShare: activityKey && profile.activityShares[activityKey] !== undefined
        ? roundShare(profile.activityShares[activityKey]!)
        : null,
      reasons,
      avoids,
      reviewRows: profile.reviewRows,
    };
  });

  const activityOption = ACTIVITY_OPTIONS.find((option) => option.key === answers.activity);
  const activity = answers.activity === NO_ACTIVITY
    ? { key: NO_ACTIVITY, title: "Не уверен — пропустить" }
    : activityOption
      ? { key: activityOption.key, title: activityOption.title }
      : null;

  const snapshot: ResultSnapshot = {
    schemaVersion: RESULT_SNAPSHOT_SCHEMA_VERSION,
    releaseKey: data.releaseKey,
    answers: {
      interests: [...answers.interests],
      activity: answers.activity,
      avoid: [...answers.avoid],
      comparisons: answers.comparisons.map(({ left, right, value }) => ({ left, right, value })),
    },
    preferences: {
      interests: answers.interests
        .filter((code) => code !== UNKNOWN_INTEREST)
        .map((code) => ({ code, title: categoryTitle(categories, code) })),
      activity,
      avoid: answers.avoid
        .filter((code) => code !== NO_AVOID)
        .map((code) => ({ code, title: categoryTitle(categories, code) })),
    },
    recommendations,
    otherPrograms: hasSignal ? ranked.slice(5).map(({ profile, score }) => ({
      programKey: profile.program.external_key,
      code: profile.program.code || "—",
      name: profile.program.name || "Образовательная программа",
      score: Math.max(0, Math.min(100, Math.round(score))),
    })) : [],
    rankedProgramCount: ranked.length,
    programCount: data.programs.length,
  };
  return fitSnapshotBudget(snapshot);
}

export function snapshotByteLength(snapshot: ResultSnapshot): number {
  return new TextEncoder().encode(JSON.stringify(snapshot)).length;
}

/**
 * The compact remainder list is optional under the hard body budget: trim its
 * tail (never the detailed top five) only if a catalogue outgrows the bound.
 */
function fitSnapshotBudget(snapshot: ResultSnapshot): ResultSnapshot {
  if (snapshotByteLength(snapshot) <= MAX_RESULT_SNAPSHOT_BYTES) return snapshot;
  const others = [...snapshot.otherPrograms];
  while (others.length > 0) {
    others.pop();
    const candidate = { ...snapshot, otherPrograms: others };
    if (snapshotByteLength(candidate) <= MAX_RESULT_SNAPSHOT_BYTES) return candidate;
  }
  return { ...snapshot, otherPrograms: [] };
}

function apiBase(): string {
  return ((import.meta.env.VITE_API_BASE_URL as string | undefined) ?? "").replace(/\/$/, "");
}

async function postJson(path: string, body: unknown): Promise<{ status: number; value: unknown }> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15_000);
  let response: Response;
  try {
    response = await fetch(`${apiBase()}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body),
      cache: "no-store",
      credentials: "omit",
      referrerPolicy: "no-referrer",
      signal: controller.signal,
    });
  } catch (error) {
    if (controller.signal.aborted) throw new ResultShareError("request_timeout", "The result request timed out.");
    throw new ResultShareError("network_error", error instanceof Error ? error.message : "The result request failed.");
  } finally {
    clearTimeout(timer);
  }
  let value: unknown = null;
  try {
    value = await response.json();
  } catch {
    if (response.ok) throw new ResultShareError("contract_error", "The result response is not valid JSON.", response.status);
  }
  if (!response.ok) {
    const envelope = value && typeof value === "object" && "error" in value
      ? (value as { error?: { code?: unknown } }).error
      : null;
    const code = envelope && typeof envelope.code === "string" ? envelope.code : `http_${response.status}`;
    throw new ResultShareError(code, "The result request was rejected.", response.status);
  }
  return { status: response.status, value };
}

export async function saveProfTestResult(token: string, snapshot: ResultSnapshot): Promise<"created" | "existing"> {
  if (!RESULT_TOKEN_PATTERN.test(token)) throw new ResultShareError("invalid_token", "The result token is invalid.");
  const { value } = await postJson("/api/v1/prof-test/results", { token, snapshot });
  const status = value && typeof value === "object" ? (value as { status?: unknown }).status : null;
  if (status !== "created" && status !== "existing") {
    throw new ResultShareError("contract_error", "The save response is invalid.");
  }
  return status;
}

export async function resolveProfTestResult(token: string): Promise<ResultSnapshot> {
  if (!RESULT_TOKEN_PATTERN.test(token)) throw new ResultShareError("invalid_token", "The result token is invalid.");
  const { value } = await postJson("/api/v1/prof-test/results/resolve", { token });
  const snapshot = value && typeof value === "object" ? (value as { snapshot?: unknown }).snapshot : null;
  if (!isResultSnapshot(snapshot)) {
    throw new ResultShareError("contract_error", "The saved result has an invalid shape.");
  }
  return snapshot;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isText(value: unknown, maximum: number): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= maximum;
}

function isScore(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 100;
}

function isShare(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 1;
}

function isReason(value: unknown): value is ResultReason {
  return isRecord(value) && isText(value.code, 64) && isText(value.title, 160)
    && isShare(value.share);
}

function isRecommendation(value: unknown): value is ResultRecommendation {
  return isRecord(value)
    && typeof value.rank === "number" && Number.isInteger(value.rank) && value.rank >= 1 && value.rank <= 5
    && typeof value.alternative === "boolean"
    && isText(value.programKey, 128) && isText(value.code, 64) && isText(value.name, 300)
    && (value.directionName === null || isText(value.directionName, 300))
    && Array.isArray(value.departments) && value.departments.length <= 4
    && value.departments.every((department) => isRecord(department)
      && (department.code === null || isText(department.code, 32))
      && (department.name === null || isText(department.name, 200)))
    && isScore(value.score)
    && (value.activityShare === null || isShare(value.activityShare))
    && Array.isArray(value.reasons) && value.reasons.length <= 3 && value.reasons.every(isReason)
    && Array.isArray(value.avoids) && value.avoids.length <= 3 && value.avoids.every(isReason)
    && typeof value.reviewRows === "number" && Number.isInteger(value.reviewRows) && value.reviewRows >= 0;
}

function isOtherProgram(value: unknown): value is ResultOtherProgram {
  return isRecord(value) && isText(value.programKey, 128) && isText(value.code, 64)
    && isText(value.name, 300) && isScore(value.score);
}

function isPreferenceItem(value: unknown): value is ResultPreferenceItem {
  return isRecord(value) && isText(value.code, 64) && isText(value.title, 160);
}

export function isResultSnapshot(value: unknown): value is ResultSnapshot {
  if (!isRecord(value) || value.schemaVersion !== RESULT_SNAPSHOT_SCHEMA_VERSION
    || !isText(value.releaseKey, 512)) return false;
  const answers = value.answers;
  if (!isRecord(answers)
    || !Array.isArray(answers.interests) || answers.interests.length > 5
    || !Array.isArray(answers.avoid) || answers.avoid.length > 3
    || typeof answers.activity !== "string"
    || !Array.isArray(answers.comparisons) || answers.comparisons.length > 4) return false;
  const preferences = value.preferences;
  if (!isRecord(preferences)
    || !Array.isArray(preferences.interests) || preferences.interests.length > 5
    || !preferences.interests.every(isPreferenceItem)
    || !Array.isArray(preferences.avoid) || preferences.avoid.length > 3
    || !preferences.avoid.every(isPreferenceItem)
    || !(preferences.activity === null
      || (isRecord(preferences.activity) && isText(preferences.activity.key, 64) && isText(preferences.activity.title, 160)))) return false;
  return Array.isArray(value.recommendations) && value.recommendations.length <= 5
    && value.recommendations.every(isRecommendation)
    && Array.isArray(value.otherPrograms) && value.otherPrograms.length <= 200
    && value.otherPrograms.every(isOtherProgram)
    && typeof value.rankedProgramCount === "number" && Number.isInteger(value.rankedProgramCount)
    && typeof value.programCount === "number" && Number.isInteger(value.programCount);
}
