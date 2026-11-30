import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { trackEvent } from "@/shared/analytics/analytics";
import { Link, useSearchParams } from "react-router";
import { comparisonPath } from "@/shared/sharing/links";
import { readSharedResult } from "./shared-result";
import { ComparisonMorph } from "@/shared/ui/comparison-morph";
import { ScreenLoader } from "@/shared/ui/screen-loader";
import { programPath } from "@/features/catalog/program-path";
import { programDepartments } from "@/features/catalog/program-identity";
import { DepartmentList } from "@/shared/ui/department-badge";
import {
  AcademicApiContractError,
  AcademicApiError,
  AcademicReleaseMismatchError,
} from "@/shared/api/client";
import { useComparisonSelection, comparisonSelection } from "@/shared/browser-state/hooks";
import {
  APPLICANT_PROFILE_KEY,
  LEGACY_APPLICANT_PROFILE_KEY,
  readApplicantScores,
} from "@/shared/browser-state/storage";
import { formatCount, russianPlural, safeExternalUrl } from "@/features/catalog/model";
import { AndromedaHeader } from "@/widgets/andromeda-navigation/andromeda-header";
import { loadProfTestAdmissionStatus, loadProfTestData, type ProfTestAdmissionStatus } from "./api";
import { profTestLog } from "./logger";
import {
  ACTIVITY_OPTIONS,
  MAX_AVOID,
  MAX_COMPARISONS,
  MAX_INTERESTS,
  NO_ACTIVITY,
  NO_AVOID,
  PAIR_CHOICES,
  UNKNOWN_INTEREST,
  admissionScoreStatus,
  emptyAnswers,
  normalizedCategoryShare,
  preferenceWeights,
  rankPrograms,
  selectAdaptivePair,
  shouldFinishAfterComparison,
  type CareerTestAnswers,
  type SubjectCategory,
} from "./model";
import type { ProfTestData, ProfTestLoadProgress } from "./api";
import { readProfTestSession, saveProfTestSession, type FlowSnapshot, type FlowState } from "./session";
import styles from "./prof-test.module.css";
import { categoryPresentation } from "./presentation";
import { PreferencesView } from "./preferences-view";
import { ResultSharePanel, type ResultShareStatus } from "./result-share-panel";
import { SavedResultView } from "./saved-result-view";
import {
  ResultShareError,
  buildResultSnapshot,
  canCreateResultLink,
  getOrCreateResultToken,
  readResultFragment,
  resetResultToken,
  resolveProfTestResult,
  resultLink,
  saveProfTestResult,
  type ResultFragment,
  type ResultSnapshot,
} from "./result-share";

type LoadState =
  | { readonly status: "loading"; readonly progress: ProfTestLoadProgress }
  | { readonly status: "error"; readonly message: string }
  | { readonly status: "ready"; readonly data: ProfTestData };

type AdmissionState =
  | { readonly status: "loading" }
  | { readonly status: "unavailable" }
  | { readonly status: "ready"; readonly data: ProfTestAdmissionStatus };

type SavedState =
  | { readonly status: "none" }
  | { readonly status: "loading" }
  | { readonly status: "invalid"; readonly message: string }
  | { readonly status: "error"; readonly message: string; readonly retryable: boolean }
  | { readonly status: "ready"; readonly snapshot: ResultSnapshot };

function savedErrorMessage(error: unknown): { message: string; retryable: boolean; notFound: boolean } {
  if (error instanceof ResultShareError) {
    if (error.code === "result_not_found") {
      return { message: "Ссылка недействительна, устарела или результат был удалён.", retryable: false, notFound: true };
    }
    if (error.code === "invalid_token" || error.code === "invalid_result") {
      return { message: "Ссылка на результат повреждена.", retryable: false, notFound: true };
    }
    if (error.code === "network_error" || error.code === "request_timeout") {
      return { message: "Не удалось связаться с сервисом сохранённых результатов. Проверьте подключение и повторите попытку.", retryable: true, notFound: false };
    }
    return { message: "Сервис сохранённых результатов временно недоступен. Повторите попытку позже.", retryable: true, notFound: false };
  }
  return { message: "Не удалось открыть сохранённый результат. Повторите попытку позже.", retryable: true, notFound: false };
}

const INITIAL_PROGRESS: ProfTestLoadProgress = {
  label: "Сверяем каталог и классификации активного выпуска",
  completed: 0,
  total: 0,
};

function initialFlow(): FlowState {
  return {
    phase: "interests",
    answers: emptyAnswers(),
    currentPair: null,
    draftComparison: null,
    history: [],
  };
}

function snapshot(flow: FlowState): FlowSnapshot {
  return {
    phase: flow.phase,
    answers: flow.answers,
    currentPair: flow.currentPair,
    draftComparison: flow.draftComparison,
  };
}

function errorMessage(error: unknown): string {
  if (error instanceof AcademicReleaseMismatchError) {
    return "Во время загрузки сменился активный академический выпуск. Перезагрузите страницу, чтобы собрать тест из одного выпуска.";
  }
  if (error instanceof AcademicApiError && error.code === "request_timeout") {
    return "Сервис академических данных не ответил вовремя. Попробуйте загрузить тест ещё раз.";
  }
  if (error instanceof AcademicApiError && error.code === "network_error") {
    return "Не удалось подключиться к сервису академических данных. Проверьте подключение и повторите попытку.";
  }
  if (error instanceof AcademicApiContractError) {
    return "Не удалось безопасно собрать данные для теста. Проверьте доступность и согласованность учебных планов.";
  }
  return "Не удалось загрузить учебные планы. Попробуйте ещё раз.";
}

function percent(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  return `${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 }).format(value * 100)}%`;
}

function phaseNumber(flow: FlowState): number {
  if (flow.phase === "interests") return 1;
  if (flow.phase === "activity") return 2;
  if (flow.phase === "avoid") return 3;
  return Math.min(7, 4 + flow.answers.comparisons.length);
}

function activeProfileSource(profile: ProfTestData): string {
  const key = profile.releaseKey;
  return key.length > 32 ? `${key.slice(0, 16)}…${key.slice(-8)}` : key;
}

function questionActionLabel(flow: FlowState, data: ProfTestData): string {
  if (flow.phase !== "compare" || flow.draftComparison === null || !flow.currentPair) return "Продолжить";
  return shouldFinishAfterComparison(
    data.profiles,
    flow.answers,
    flow.currentPair,
    flow.draftComparison,
  ) ? "Показать результат" : "Продолжить";
}

export function ProfTestPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const sharedResult = searchParams.get("result");
  const [sharedNotice, setSharedNotice] = useState("");
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [loadState, setLoadState] = useState<LoadState>({ status: "loading", progress: INITIAL_PROGRESS });
  const [flow, setFlow] = useState(initialFlow);
  const [applicantScores, setApplicantScores] = useState(readApplicantScores);
  const [feedback, setFeedback] = useState("");
  const [comparisonFeedback, setComparisonFeedback] = useState("");
  const [draftRestored, setDraftRestored] = useState(false);
  const [admissionResult, setAdmissionResult] = useState<{
    readonly releaseKey: string;
    readonly state: AdmissionState;
  } | null>(null);
  const questionRef = useRef<HTMLElement>(null);
  const resultsRef = useRef<HTMLElement>(null);
  const previousQuestion = useRef<string | null>(null);
  const comparisonKeys = useComparisonSelection();
  const viewMode = searchParams.get("view") === "preferences";
  const savedMode = useRef<ResultFragment>({ kind: "none" });
  const [saved, setSaved] = useState<SavedState>({ status: "none" });
  const [savedAttempt, setSavedAttempt] = useState(0);
  const [hashAttempt, setHashAttempt] = useState(0);
  const [shareState, setShareState] = useState<ResultShareStatus | { readonly status: "idle" }>({ status: "idle" });
  const pendingShare = useRef<{ readonly token: string; readonly snapshot: ResultSnapshot } | null>(null);
  const attemptedShare = useRef<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const fragment = readResultFragment(window.location.hash);
      savedMode.current = fragment;
      if (fragment.kind === "none") {
        if (!cancelled) setSaved({ status: "none" });
        return;
      }
      if (fragment.kind === "invalid") {
        if (!cancelled) setSaved({ status: "invalid", message: "Ссылка на результат повреждена." });
        return;
      }
      if (fragment.kind !== "token") return;
      setSaved({ status: "loading" });
      try {
        const snapshot = await resolveProfTestResult(fragment.token);
        if (!cancelled) setSaved({ status: "ready", snapshot });
      } catch (error) {
        if (cancelled) return;
        const mapped = savedErrorMessage(error);
        setSaved(mapped.notFound
          ? { status: "invalid", message: mapped.message }
          : { status: "error", message: mapped.message, retryable: mapped.retryable });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [savedAttempt, hashAttempt]);

  useEffect(() => {
    const refreshFromLocation = () => setHashAttempt((value) => value + 1);
    window.addEventListener("hashchange", refreshFromLocation);
    window.addEventListener("popstate", refreshFromLocation);
    return () => {
      window.removeEventListener("hashchange", refreshFromLocation);
      window.removeEventListener("popstate", refreshFromLocation);
    };
  }, []);

  function retrySavedResult() {
    setSaved({ status: "loading" });
    setSavedAttempt((attempt) => attempt + 1);
  }

  function leaveSavedResult() {
    resetResultToken();
    window.location.replace("/discover");
  }

  useEffect(() => {
    if (savedMode.current.kind !== "none") return;
    const controller = new AbortController();
    const abort = () => controller.abort();
    const resume = (event: PageTransitionEvent) => {
      if (event.persisted) {
        setLoadState({ status: "loading", progress: INITIAL_PROGRESS });
        setLoadAttempt((attempt) => attempt + 1);
      }
    };
    window.addEventListener("beforeunload", abort);
    window.addEventListener("pagehide", abort);
    window.addEventListener("pageshow", resume);
    void loadProfTestData(controller.signal, (progress) => {
      if (!controller.signal.aborted) setLoadState({ status: "loading", progress });
    }).then((data) => {
      if (!controller.signal.aborted) {
        let restored = readProfTestSession(data.releaseKey, data.categories);
        setSharedNotice("");
        if (sharedResult !== null) {
          try {
            restored = readSharedResult(sharedResult, data.releaseKey, data.categories);
            setSharedNotice("Открыт результат по ссылке. Рекомендации восстановлены по сохранённым ответам.");
          } catch (error) {
            const message = error instanceof Error ? error.message : "Не удалось открыть результат по ссылке.";
            setSharedNotice(restored ? `${message} Ваши сохранённые ответы восстановлены.` : message);
          }
        }
        setFlow(restored ?? initialFlow());
        setDraftRestored(Boolean(restored));
        setLoadState({ status: "ready", data });
      }
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setLoadState({ status: "error", message: errorMessage(error) });
    }).finally(() => window.removeEventListener("beforeunload", abort));
    return () => {
      window.removeEventListener("beforeunload", abort);
      window.removeEventListener("pagehide", abort);
      window.removeEventListener("pageshow", resume);
      controller.abort();
    };
  }, [loadAttempt, sharedResult, hashAttempt]);

  const readyReleaseKey = loadState.status === "ready" ? loadState.data.releaseKey : null;
  const admissionState = admissionResult?.releaseKey === readyReleaseKey
    ? admissionResult.state
    : { status: "loading" as const };
  useEffect(() => {
    if (!readyReleaseKey) return;
    const controller = new AbortController();
    const abort = () => controller.abort();
    window.addEventListener("beforeunload", abort);
    window.addEventListener("pagehide", abort);
    void loadProfTestAdmissionStatus(readyReleaseKey, controller.signal).then((data) => {
      if (!controller.signal.aborted) setAdmissionResult({ releaseKey: readyReleaseKey, state: { status: "ready", data } });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) {
        profTestLog.warn("admission-load.release-or-contract-failure", { releaseKey: readyReleaseKey, error: error instanceof Error ? error.message : String(error) });
        setAdmissionResult({ releaseKey: readyReleaseKey, state: { status: "unavailable" } });
      }
    }).finally(() => window.removeEventListener("beforeunload", abort));
    return () => {
      window.removeEventListener("beforeunload", abort);
      window.removeEventListener("pagehide", abort);
      controller.abort();
    };
  }, [readyReleaseKey]);

  useEffect(() => {
    profTestLog.debug("flow.phase.changed", { phase: flow.phase, comparisonCount: flow.answers.comparisons.length, historyDepth: flow.history.length });
  }, [flow.answers.comparisons.length, flow.history.length, flow.phase]);

  useEffect(() => {
    // Shared-link notices explain whose result is displayed. Keep them in view
    // instead of scrolling past them when a link restores the result phase.
    if (flow.phase !== "results" || sharedResult !== null) return;
    const frame = window.requestAnimationFrame(() => {
      const behavior = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
      resultsRef.current?.focus({ preventScroll: true });
      resultsRef.current?.scrollIntoView({ behavior, block: "start" });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [flow.phase, sharedResult]);

  useEffect(() => {
    if (!viewMode || flow.phase !== "results") return;
    const frame = window.requestAnimationFrame(() => {
      const view = document.getElementById("prof-preferences-view");
      view?.focus({ preventScroll: true });
      view?.scrollIntoView({ block: "start" });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [flow.phase, viewMode]);

  useEffect(() => {
    const refreshScores = (event: StorageEvent) => {
      if (event.key === null || event.key === APPLICANT_PROFILE_KEY || event.key === LEGACY_APPLICANT_PROFILE_KEY) {
        setApplicantScores(readApplicantScores());
      }
    };
    window.addEventListener("storage", refreshScores);
    return () => window.removeEventListener("storage", refreshScores);
  }, []);

  const data = loadState.status === "ready" ? loadState.data : null;
  const analyticsStep = useRef<string | null>(null);
  useEffect(() => {
    if (!data) return;
    const step = `${flow.phase}:${flow.answers.comparisons.length}`;
    if (analyticsStep.current === step) return;
    const previous = analyticsStep.current;
    analyticsStep.current = step;
    if (flow.phase === "results") {
      trackEvent("prof_test_result_viewed", { source: sharedResult ? "shared_link" : draftRestored ? "restored" : "test" });
      if (previous !== null && !sharedResult) trackEvent("prof_test_completed", { comparison_count: flow.answers.comparisons.length });
    } else trackEvent("prof_test_step_viewed", { step: flow.phase, comparison_count: flow.answers.comparisons.length });
  }, [data, flow.phase, flow.answers.comparisons.length, sharedResult, draftRestored]);
  useEffect(() => {
    if (data) saveProfTestSession(data.releaseKey, flow);
  }, [data, flow]);
  useEffect(() => {
    if (!data || flow.phase === "results") return;
    const questionSignature = `${flow.phase}:${flow.currentPair?.left ?? ""}:${flow.currentPair?.right ?? ""}`;
    const shouldScroll = previousQuestion.current !== null && previousQuestion.current !== questionSignature;
    previousQuestion.current = questionSignature;
    const frame = requestAnimationFrame(() => {
      questionRef.current?.focus({ preventScroll: true });
      if (shouldScroll) questionRef.current?.scrollIntoView({ block: "start", behavior: "auto" });
    });
    return () => cancelAnimationFrame(frame);
  }, [data, flow.phase, flow.currentPair?.left, flow.currentPair?.right]);
  const categoryByCode = useMemo(
    () => new Map((data?.categories ?? []).map((category) => [category.code, category])),
    [data],
  );
  const ranked = useMemo(
    () => data && flow.phase === "results" ? rankPrograms(data.profiles, flow.answers) : [],
    [data, flow.answers, flow.phase],
  );
  const resultSnapshot = useMemo(
    () => data && flow.phase === "results"
      ? buildResultSnapshot({ data, answers: flow.answers, ranked, categories: categoryByCode })
      : null,
    [data, flow.phase, flow.answers, ranked, categoryByCode],
  );
  const hasRankingSignal = ranked.some((item) => item.score > 0);

  const persistShare = useCallback(async (token: string, snapshot: ResultSnapshot) => {
    const isCurrent = () => pendingShare.current?.token === token && pendingShare.current.snapshot === snapshot;
    setShareState({ status: "saving" });
    try {
      await saveProfTestResult(token, snapshot);
      if (!isCurrent()) return;
      setShareState({ status: "ready", link: resultLink(token, window.location.origin) });
      trackEvent("prof_test_result_saved");
    } catch (error) {
      if (!isCurrent()) return;
      const code = error instanceof ResultShareError ? error.code : "";
      const networkFailure = code === "network_error" || code === "request_timeout";
      const tooLarge = code === "snapshot_too_large";
      setShareState({
        status: "error",
        message: tooLarge
          ? "Результат слишком большой для короткой ссылки. Результаты ниже доступны полностью."
          : networkFailure
            ? "Не удалось сохранить ссылку из-за сетевой ошибки. Результаты ниже доступны полностью."
            : "Не удалось сохранить ссылку. Результаты ниже доступны полностью.",
        retryable: !tooLarge,
      });
    }
  }, []);

  useEffect(() => {
    if (!data || flow.phase !== "results" || !resultSnapshot || savedMode.current.kind !== "none") return;
    const signature = `${data.releaseKey}:${JSON.stringify(flow.answers)}`;
    if (attemptedShare.current === signature) return;
    attemptedShare.current = signature;
    void (async () => {
      if (!canCreateResultLink()) {
        setShareState({
          status: "error",
          message: "Ссылки на результат создаются только по HTTPS или на localhost. Результаты ниже доступны полностью.",
          retryable: false,
        });
        return;
      }
      const token = getOrCreateResultToken(data.releaseKey, flow.answers);
      pendingShare.current = { token, snapshot: resultSnapshot };
      await persistShare(token, resultSnapshot);
    })();
  }, [data, flow.phase, resultSnapshot, flow.answers, persistShare]);

  const retryShare = useCallback(() => {
    const pending = pendingShare.current;
    if (pending) void persistShare(pending.token, pending.snapshot);
  }, [persistShare]);

  function resetShareTracking() {
    resetResultToken();
    pendingShare.current = null;
    attemptedShare.current = null;
    setShareState({ status: "idle" });
  }

  function updateAnswers(update: (answers: CareerTestAnswers) => CareerTestAnswers) {
    profTestLog.debug("answers.update.requested", { phase: flow.phase });
    setFlow((current) => ({ ...current, answers: update(current.answers) }));
    setFeedback("");
  }

  function toggleInterest(code: string) {
    if (code === UNKNOWN_INTEREST) {
      updateAnswers((answers) => ({
        ...answers,
        interests: answers.interests.includes(UNKNOWN_INTEREST) ? [] : [UNKNOWN_INTEREST],
      }));
      return;
    }
    const isSelected = flow.answers.interests.includes(code);
    if (!isSelected && flow.answers.interests.filter((item) => item !== UNKNOWN_INTEREST).length >= MAX_INTERESTS) {
      setFeedback(`Можно выбрать не больше ${MAX_INTERESTS} предметных областей.`);
      return;
    }
    updateAnswers((answers) => {
      const selected = answers.interests.includes(code);
      return {
        ...answers,
        interests: selected
          ? answers.interests.filter((item) => item !== code)
          : [...answers.interests.filter((item) => item !== UNKNOWN_INTEREST), code],
      };
    });
  }

  function toggleAvoid(code: string) {
    if (code === NO_AVOID) {
      updateAnswers((answers) => ({ ...answers, avoid: answers.avoid.includes(NO_AVOID) ? [] : [NO_AVOID] }));
      return;
    }
    const isSelected = flow.answers.avoid.includes(code);
    if (!isSelected && flow.answers.avoid.filter((item) => item !== NO_AVOID).length >= MAX_AVOID) {
      setFeedback(`Можно отметить не больше ${MAX_AVOID} нежелательных областей.`);
      return;
    }
    updateAnswers((answers) => {
      const selected = answers.avoid.includes(code);
      return {
        ...answers,
        avoid: selected ? answers.avoid.filter((item) => item !== code) : [...answers.avoid.filter((item) => item !== NO_AVOID), code],
      };
    });
  }

  function goBack() {
    profTestLog.debug("flow.back.requested", { phase: flow.phase, historyDepth: flow.history.length });
    setFeedback("");
    setFlow((current) => {
      const previous = current.history.at(-1);
      if (!previous) return current;
      const answers = previous.phase === "compare"
        ? previous.answers
        : {
            ...previous.answers,
            interests: current.answers.interests,
            activity: current.answers.activity,
            avoid: current.answers.avoid,
          };
      return { ...previous, answers, history: current.history.slice(0, -1) };
    });
  }

  function continueTest() {
    if (!data) return;
    if (flow.phase === "interests") trackEvent("prof_test_started");
    profTestLog.info("flow.continue", { phase: flow.phase, comparisonCount: flow.answers.comparisons.length });
    setFeedback("");
    setFlow((current) => {
      if (current.phase === "interests") {
        return {
          phase: "activity",
          answers: current.answers,
          currentPair: null,
          draftComparison: null,
          history: [...current.history, snapshot(current)],
        };
      }
      if (current.phase === "activity") {
        return {
          phase: "avoid",
          answers: current.answers,
          currentPair: null,
          draftComparison: null,
          history: [...current.history, snapshot(current)],
        };
      }
      if (current.phase === "avoid") {
        const pair = selectAdaptivePair(data.profiles, data.categories, current.answers);
        return {
          phase: pair ? "compare" : "results",
          answers: current.answers,
          currentPair: pair,
          draftComparison: null,
          history: [...current.history, snapshot(current)],
        };
      }
      if (current.phase === "compare" && current.currentPair && current.draftComparison !== null) {
        const nextAnswers: CareerTestAnswers = {
          ...current.answers,
          comparisons: [...current.answers.comparisons, {
            left: current.currentPair.left,
            right: current.currentPair.right,
            value: current.draftComparison,
          }],
        };
        const finish = shouldFinishAfterComparison(
          data.profiles,
          current.answers,
          current.currentPair,
          current.draftComparison,
        );
        const pair = finish ? null : selectAdaptivePair(data.profiles, data.categories, nextAnswers);
        return {
          phase: finish || !pair ? "results" : "compare",
          answers: nextAnswers,
          currentPair: pair,
          draftComparison: null,
          history: [...current.history, snapshot(current)],
        };
      }
      return current;
    });
  }

  function restartTest() {
    trackEvent("prof_test_restarted");
    profTestLog.info("flow.restart", { phase: flow.phase });
    setFlow(initialFlow());
    setFeedback("");
    setComparisonFeedback("");
    setDraftRestored(false);
    clearResultLink(initialFlow());
  }

  function editAnswers() {
    const next = { ...initialFlow(), answers: { ...flow.answers, comparisons: [] } };
    setFlow(next);
    clearResultLink(next);
    setFeedback("");
  }

  function clearResultLink(next: FlowState) {
    resetShareTracking();
    setSharedNotice("");
    const params = new URLSearchParams(searchParams);
    const hadResult = params.has("result");
    const hadView = params.has("view");
    if (!hadResult && !hadView) return;
    params.delete("result");
    params.delete("view");
    if (data) saveProfTestSession(data.releaseKey, next);
    setSearchParams(params, { replace: true, preventScrollReset: true });
  }

  function openPreferences() {
    const params = new URLSearchParams(searchParams);
    params.set("view", "preferences");
    setSearchParams(params, { preventScrollReset: true });
  }

  function closePreferences() {
    const params = new URLSearchParams(searchParams);
    params.delete("view");
    setSearchParams(params, { replace: true, preventScrollReset: true });
  }

  function toggleComparison(programKey: string, selected: boolean) {
    if (!selected && comparisonKeys.length >= 3) {
      setComparisonFeedback("В сравнении уже три программы. Удалите одну на странице сравнения, чтобы добавить новую.");
      return false;
    }
    if (comparisonSelection.toggle(programKey, !selected) === "unavailable") {
      setComparisonFeedback("Не удалось сохранить выбор. Проверь настройки браузера и повтори попытку.");
      return false;
    }
    profTestLog.info("comparison-selection.changed", { programKey, selected: !selected, currentCount: comparisonKeys.length + (selected ? -1 : 1) });
    setComparisonFeedback(selected ? "Программа удалена из списка сравнения." : "Программа добавлена в список сравнения.");
    return true;
  }

  function retryLoad() {
    setLoadState({ status: "loading", progress: INITIAL_PROGRESS });
    setLoadAttempt((attempt) => attempt + 1);
    setFeedback("");
  }

  const canContinue = flow.phase === "interests"
    ? flow.answers.interests.length > 0
    : flow.phase === "activity"
      ? Boolean(flow.answers.activity)
      : flow.phase === "avoid"
        ? true
        : flow.phase === "compare" && flow.draftComparison !== null;
  const step = phaseNumber(flow);
  const selectedMain = ranked.slice(0, 3);
  const alternatives = ranked.slice(3, 5);
  const hasSubjectPreference = [...preferenceWeights(flow.answers).values()].some((weight) => weight > 0);
  const interestLabels = flow.answers.interests
    .filter((code) => code !== UNKNOWN_INTEREST)
    .map((code) => categoryByCode.get(code))
    .filter((category): category is SubjectCategory => Boolean(category))
    .map((category) => categoryPresentation(category).title);
  const avoidLabels = flow.answers.avoid
    .filter((code) => code !== NO_AVOID)
    .map((code) => categoryByCode.get(code)?.name ?? `Категория ${code}`);
  const activityLabel = ACTIVITY_OPTIONS.find((option) => option.key === flow.answers.activity)?.title
    ?? (flow.answers.activity === NO_ACTIVITY ? "Не уверен — пропустить" : "Формат занятий без предпочтения");
  const comparedPrograms = selectedMain.map((item) => item.profile.program);

  return (
    <div className={styles.page}>
      <AndromedaHeader />
      <main className={styles.main}>
        <section className={styles.intro} aria-labelledby="prof-test-title">
          <div>
            <h1 className={styles.title} id="prof-test-title">{saved.status !== "none" ? "Сохранённый результат" : viewMode && flow.phase === "results" ? "Твои предпочтения" : flow.phase === "results" ? "Твои рекомендации" : "Найди своё направление"}</h1>
          </div>
        </section>

        {loadState.status === "loading" && saved.status === "none" ? (
          <section className={styles.shell} aria-label="Загрузка проф-теста" aria-busy="true">
            <ScreenLoader label="Готовим профтест" />
          </section>
        ) : null}

        {loadState.status === "error" && saved.status === "none" ? (
          <section className={styles.shell} aria-label="Проф-тест недоступен">
            <div className={styles.unavailable} role="alert">
              <strong>Не удалось подключить учебные планы</strong>
              <p>{loadState.message}</p>
              <button className={`${styles.button} ${styles.buttonBlue}`} type="button" onClick={retryLoad}>Повторить загрузку</button>
            </div>
          </section>
        ) : null}

        {saved.status === "loading" ? (
          <section className={styles.shell} aria-label="Загрузка сохранённого результата" aria-busy="true">
            <ScreenLoader label="Открываем сохранённый результат" />
          </section>
        ) : null}

        {saved.status === "invalid" || saved.status === "error" ? (
          <section className={styles.shell} aria-label="Сохранённый результат недоступен">
            <div className={styles.unavailable} role="alert">
              <strong>{saved.status === "invalid" ? "Ссылка на результат недействительна" : "Не удалось открыть сохранённый результат"}</strong>
              <p>{saved.message}</p>
              <div className={styles.resultsFooter}>
                {saved.status === "error" && saved.retryable ? (
                  <button className={`${styles.button} ${styles.buttonSecondary}`} type="button" onClick={retrySavedResult}>Повторить</button>
                ) : null}
                <button className={`${styles.button} ${styles.buttonBlue}`} type="button" onClick={leaveSavedResult}>Пройти тест заново</button>
              </div>
            </div>
          </section>
        ) : null}

        {saved.status === "ready" ? <SavedResultView snapshot={saved.snapshot} onRestart={leaveSavedResult} /> : null}

        {sharedNotice && <p className={styles.resultsMethodNote} role="status">{sharedNotice}</p>}
        {data && flow.phase !== "results" ? (
          <section className={styles.shell} aria-labelledby="test-experience-title" aria-busy="false">
            <h2 className={styles.srOnly} id="test-experience-title">Подбор образовательной программы</h2>
            <div className={styles.panel}>
              <header className={styles.progressHead}>
                <div>
                  <p className={styles.sectionKicker}>{flow.phase === "interests" ? "01 / Интересы" : flow.phase === "activity" ? "02 / Формат учёбы" : flow.phase === "avoid" ? "03 / Предпочтения" : "04 / Уточнение"}</p>
                  <p className={styles.stepCount}>Вопрос {step} <span>из 7 максимум</span></p>
                </div>
                <button className={styles.restartLink} type="button" onClick={restartTest}>Начать заново</button>
              </header>
              <div
                className={styles.progressTrack}
                role="progressbar"
                aria-label="Ход теста"
                aria-valuemin={1}
                aria-valuemax={7}
                aria-valuenow={step}
              >
                <span style={{ width: `${Math.min(100, (step / 7) * 100)}%` }} />
              </div>
              <ol className={styles.flowSteps} aria-label="Этапы подбора">
                {["Интересы", "Формат", "Предпочтения", "Уточнение"].map((label, index) => <li key={label} aria-current={(flow.phase === "interests" ? 0 : flow.phase === "activity" ? 1 : flow.phase === "avoid" ? 2 : 3) === index ? "step" : undefined}><span aria-hidden="true">{index + 1}</span>{label}</li>)}
              </ol>
              {draftRestored ? <p className={styles.sourceNote}>Продолжим с сохранённого шага.</p> : null}

              <section key={flow.phase === "compare" ? `compare:${flow.answers.comparisons.length}` : flow.phase} className={styles.question} ref={questionRef} tabIndex={-1} aria-labelledby="prof-question-title">
                {flow.phase === "interests" ? (
                  <>
                    <QuestionHeading title="Что тебе интересно изучать?" description="Выбери до пяти тем. Достаточно интереса — разбираться в них уже сейчас необязательно." />
                    <button className={styles.unsureChoice} type="button" aria-pressed={flow.answers.interests.includes(UNKNOWN_INTEREST)} onClick={() => toggleInterest(UNKNOWN_INTEREST)}>
                      <span className={styles.unsureCopy}><strong>Пока трудно выбрать</strong><span>Помогут следующие вопросы</span></span>
                      <span className={styles.unsureState} aria-hidden="true">{flow.answers.interests.includes(UNKNOWN_INTEREST) ? "Выбрано ✓" : "Выбрать"}</span>
                    </button>
                    <div className={`${styles.choiceGrid} ${styles.categoryChoiceGrid}`}>
                      {data.categories.map((category) => (
                        <CategoryChoice
                          key={category.code}
                          category={category}
                          pressed={flow.answers.interests.includes(category.code)}
                          disabled={!flow.answers.interests.includes(category.code) && flow.answers.interests.filter((item) => item !== UNKNOWN_INTEREST).length >= MAX_INTERESTS}
                          onClick={() => toggleInterest(category.code)}
                        />
                      ))}
                    </div>
                  </>
                ) : null}

                {flow.phase === "activity" ? (
                  <>
                    <QuestionHeading title="Какой формат учебной работы тебе ближе?" description="Представь обычный учебный день. Что тебе приятнее делать? Выбери один вариант или пропусти, если всё зависит от предмета." />
                    <div className={styles.choiceGrid}>
                      {ACTIVITY_OPTIONS.map((option) => (
                        <button
                          key={option.key}
                          className={`${styles.choiceCard} ${styles.choiceCardActivity}`}
                          type="button"
                          aria-pressed={flow.answers.activity === option.key}
                          onClick={() => updateAnswers((answers) => ({ ...answers, activity: option.key }))}
                        >
                          <span className={styles.activityIcon} aria-hidden="true">{option.icon}</span>
                          <strong>{option.title}</strong>
                          <span>{option.detail}</span>
                        </button>
                      ))}
                      <button
                        className={`${styles.choiceCard} ${styles.choiceCardCompact}`}
                        type="button"
                        aria-pressed={flow.answers.activity === NO_ACTIVITY}
                        onClick={() => updateAnswers((answers) => ({ ...answers, activity: NO_ACTIVITY }))}
                      >
                        <span className={styles.choiceKicker}>ЛЮБОЙ ФОРМАТ</span>
                        <strong>Не уверен — пропустить</strong>
                        <span>Тогда учтём только интересы.</span>
                      </button>
                    </div>
                    <div className={styles.choiceGridFooter}><span>Интересы важнее формата. Мы учитываем формат только при наличии сопоставимых данных в учебных планах.</span></div>
                  </>
                ) : null}

                {flow.phase === "avoid" ? (
                  <>
                    <QuestionHeading title={<>Какие области хотелось бы изучать <strong className={styles.emphasis}>меньше</strong>?</>} description="Необязательный вопрос. Выбери до трёх тем или просто продолжи. Мы учтём пожелание, но не исключим программы целиком." />
                    <div className={`${styles.choiceGrid} ${styles.categoryChoiceGrid}`}>
                      {data.categories.map((category) => (
                        <CategoryChoice
                          key={category.code}
                          category={category}
                          pressed={flow.answers.avoid.includes(category.code)}
                          disabled={!flow.answers.avoid.includes(category.code) && flow.answers.avoid.filter((item) => item !== NO_AVOID).length >= MAX_AVOID}
                          onClick={() => toggleAvoid(category.code)}
                        />
                      ))}
                      <button
                        className={`${styles.choiceCard} ${styles.choiceCardCompact}`}
                        type="button"
                        aria-pressed={flow.answers.avoid.includes(NO_AVOID)}
                        onClick={() => toggleAvoid(NO_AVOID)}
                      >
                        <span className={styles.choiceKicker}>МОЖНО ПРОПУСТИТЬ</span>
                        <strong>Готов попробовать всё</strong>
                        <span>Нет тем, которых хочется избегать.</span>
                      </button>
                    </div>
                    <div className={styles.choiceGridFooter}>
                      <span>Нежелательные области не удаляют программу из рекомендаций.</span>
                    </div>
                  </>
                ) : null}

                {flow.phase === "compare" ? (
                  <>
                    {flow.currentPair ? (
                      <>
                        <QuestionHeading title="Что из двух хочется изучать чаще?" description="Представь, что выбираешь занятие на свободный день. Что тебя больше увлечёт? Если разницы нет или не нравятся обе темы, выбери «Одинаково»." />
                        <div className={styles.pairQuestion}>
                          <PairSide category={categoryByCode.get(flow.currentPair.left)} label="A" />
                          <span className={styles.pairVs}>ИЛИ</span>
                          <PairSide category={categoryByCode.get(flow.currentPair.right)} label="B" />
                        </div>
                        <div className={styles.pairOptions} role="group" aria-label="Первое или второе занятие">
                          {PAIR_CHOICES.map((choice) => (
                            <button
                              key={choice.value}
                              className={styles.pairOption}
                              type="button"
                              aria-label={choice.title}
                              aria-pressed={flow.draftComparison === choice.value}
                              onClick={() => {
                                setFlow((current) => ({ ...current, draftComparison: choice.value }));
                                setFeedback("");
                              }}
                            >
                              <span>{choice.title}</span>
                              <small>{choice.note}</small>
                            </button>
                          ))}
                        </div>
                      </>
                    ) : (
                      <p className={styles.feedback}>Для нового сравнения недостаточно разных предметных областей. Покажем результаты по уже данным ответам.</p>
                    )}
                  </>
                ) : null}
              </section>

              <p className={styles.feedback} aria-live="polite">{feedback}</p>
              <footer className={styles.controls}>
                {flow.history.length > 0 ? <button className={`${styles.button} ${styles.buttonSecondary}`} type="button" onClick={goBack}>Назад</button> : <span />}
                <span className={styles.controlsHint}>
                  {flow.phase === "compare" ? `${flow.answers.comparisons.length + 1} из ${MAX_COMPARISONS} сравнений максимум` : flow.phase === "avoid" ? "Этот вопрос можно пропустить" : "Ответ можно изменить кнопкой «Назад»"}
                </span>
                <button className={`${styles.button} ${styles.buttonBlue}`} type="button" disabled={!canContinue} onClick={continueTest}>{questionActionLabel(flow, data)}</button>
              </footer>
            </div>
          </section>
        ) : null}

        {data && flow.phase === "results" && !viewMode ? (
          <section className={styles.results} aria-labelledby="results-title">
            <header ref={resultsRef} className={styles.resultsIntro} tabIndex={-1}>
              <div>
                <h2 id="results-title">{hasRankingSignal ? "Лучшие совпадения" : "Уточним твои интересы"}</h2>
              </div>
              <div className={styles.resultsTotal}><strong>{formatCount(ranked.length)}</strong><span>программ с данными для сравнения</span></div>
            </header>

            {hasRankingSignal && comparedPrograms.length > 0 ? (
              <div className={styles.compareRecommendations}>
                <Link viewTransition className={`${styles.button} ${styles.buttonBlue} ${styles.compareRecommendationsAction}`} to={comparisonPath(comparedPrograms.map((program) => program.external_key))}>
                  Сравнить рекомендации
                </Link>
              </div>
            ) : null}

            <section className={styles.preferencesCard} aria-labelledby="preferences-card-title">
              <div className={styles.preferencesCardCopy}>
                <h3 id="preferences-card-title">Твои предпочтения</h3>
                <p>{interestLabels.join(" · ") || "Интересы уточнялись в сравнениях"}</p>
                <p>{activityLabel}</p>
                {avoidLabels.length ? <p>Хочется меньше: {avoidLabels.join(" · ")}</p> : null}
              </div>
              <div className={styles.preferencesCardActions}>
                <button className={`${styles.button} ${styles.buttonBlue}`} type="button" onClick={openPreferences}>Посмотреть все предпочтения</button>
                <button type="button" className={styles.restartLink} onClick={editAnswers}>Уточнить интересы</button>
              </div>
            </section>

            {hasRankingSignal && !hasSubjectPreference ? <p className={styles.resultsMethodNote} role="status">Пока подбор опирается только на формат занятий. Уточни интересы, чтобы программы различались и по содержанию дисциплин.</p> : null}
            {!hasRankingSignal ? (
              <p className={styles.resultsMethodNote} role="status">Ты пока не выделил любимые темы или формат занятий. Можно уточнить интересы или открыть все предпочтения — без персональной оценки.</p>
            ) : null}
            {hasRankingSignal ? <div className={styles.resultsGrid}>
              {[...selectedMain, ...alternatives].map((item, index) => (
                <RecommendationCard
                  key={item.profile.program.external_key}
                  item={item}
                  rank={index + 1}
                  categories={categoryByCode}
                  answers={flow.answers}
                  admissionState={admissionState}
                  applicantScores={applicantScores}
                  comparisonKeys={comparisonKeys}
                  onToggleComparison={toggleComparison}
                />
              ))}
            </div> : null}
            {shareState.status !== "idle" && <ResultSharePanel
              state={shareState}
              onRetry={retryShare}
              getReport={async () => {
                const { profTestReport } = await import("./prof-test-report");
                return profTestReport(data, flow.answers, ranked, shareState.status === "ready" ? shareState.link : "");
              }}
            />}
            {comparisonFeedback ? <p className={styles.actionFeedback} role="status" aria-live="polite">{comparisonFeedback}</p> : null}
            <details className={styles.resultsDataNote}><summary>Как устроен подбор и какие данные учтены</summary>
              <p>Индекс сравнивает содержание доступных учебных планов с выбранными интересами относительно других программ. Это не вероятность успеха или поступления и не профессиональная диагностика. Часть предметных категорий определена автоматически и требует проверки.</p>
              {data.programs.length > ranked.length ? <p>Для {formatCount(data.programs.length - ranked.length)} программ индекс не рассчитан из-за недостатка данных. Они доступны в полном списке предпочтений без оценки.</p> : null}
              <p>
                Активный академический выпуск: {activeProfileSource(data)}. Индекс учитывает доли часов по интересам, формат занятий и небольшой штраф за нежелательные области. Назначения, помеченные для проверки, участвуют в расчёте.
                Учтено {formatCount(ranked.length)} из {formatCount(data.programs.length)} программ. В {formatCount(data.totalCurriculumRows)} строках учебных планов назначена категория для {formatCount(data.assignedRows)} строк; Jev пометил {formatCount(data.reviewRows)} {russianPlural(data.reviewRows, ["назначение для проверки", "назначения для проверки", "назначений для проверки"])}.
                {data.assignedRows < data.totalCurriculumRows ? ` Ещё ${formatCount(data.totalCurriculumRows - data.assignedRows)} строк не участвуют в профессиональном профиле: дополнительные и общие дисциплины учитываются отдельно.` : ""}
                {data.unavailableProgramCount > 0 ? ` Для ${formatCount(data.unavailableProgramCount)} программ актуальный подтверждённый план недоступен.` : ""}
              </p>
            </details>
            <footer className={styles.resultsFooter}>
              <button className={`${styles.button} ${styles.buttonSecondary}`} type="button" onClick={editAnswers}>Изменить ответы</button>
              <button className={`${styles.button} ${styles.buttonBlue} ${styles.restartPrimary}`} type="button" onClick={restartTest}>Пройти заново</button>
            </footer>
          </section>
        ) : null}

        {data && flow.phase === "results" && viewMode ? (
          <PreferencesView
            data={data}
            flow={flow}
            ranked={ranked}
            hasSignal={hasRankingSignal}
            categories={categoryByCode}
            comparisonKeys={comparisonKeys}
            onToggleComparison={toggleComparison}
            onBack={closePreferences}
          />
        ) : null}
      </main>
    </div>
  );
}

function QuestionHeading({ title, description }: { readonly title: ReactNode; readonly description: string }) {
  return (
    <header className={styles.questionHeading}>
      <h2 id="prof-question-title">{title}</h2>
      <p>{description}</p>
    </header>
  );
}

function CategoryChoice({
  category,
  pressed,
  disabled,
  onClick,
}: {
  readonly category: SubjectCategory;
  readonly pressed: boolean;
  readonly disabled: boolean;
  readonly onClick: () => void;
}) {
  const copy = categoryPresentation(category);
  return (
    <button
      className={styles.choiceCard}
      type="button"
      aria-pressed={pressed}
      disabled={disabled}
      onClick={onClick}
    >
      <strong>{copy.title}</strong>
      <span className={styles.choiceDetail}>{copy.detail}</span>
      <span className={styles.srOnly}>{category.name}</span>
    </button>
  );
}

function PairSide({ category, label }: { readonly category: SubjectCategory | undefined; readonly label: "A" | "B" }) {
  if (!category) return <article className={styles.pairSide} aria-label={`Область ${label} недоступна`}><span>Область {label} недоступна</span></article>;
  const copy = categoryPresentation(category);
  return (
    <article className={styles.pairSide}>
      <span className={styles.pairSideLabel}>{label === "A" ? "Первое занятие" : "Второе занятие"}</span>
      <h3>{copy.title}</h3>
      <p>{copy.detail}</p>
    </article>
  );
}

function RecommendationCard({
  item,
  rank,
  alternative = false,
  categories,
  answers,
  admissionState,
  applicantScores,
  comparisonKeys,
  onToggleComparison,
}: {
  readonly item: ReturnType<typeof rankPrograms>[number];
  readonly rank: number;
  readonly alternative?: boolean;
  readonly categories: ReadonlyMap<string, SubjectCategory>;
  readonly answers: CareerTestAnswers;
  readonly admissionState: AdmissionState;
  readonly applicantScores: Readonly<Record<string, unknown>>;
  readonly comparisonKeys: readonly string[];
  readonly onToggleComparison: (programKey: string, selected: boolean) => boolean | void;
}) {
  const { profile, score, positivePreferences, activityFit } = item;
  const program = profile.program;
  const selected = comparisonKeys.includes(program.external_key);
  const matches = positivePreferences
    .map(([code, weight]) => ({ code, weight, share: profile.categoryShares.get(code) ?? 0, contribution: weight * normalizedCategoryShare(profile, code) }))
    .filter((match) => match.share > 0)
    .sort((left, right) => right.contribution - left.contribution)
    .slice(0, 2);
  const avoids = answers.avoid
    .filter((code) => code !== NO_AVOID)
    .map((code) => ({ code, share: profile.categoryShares.get(code) ?? 0 }))
    .filter((avoid) => avoid.share > 0)
    .sort((left, right) => right.share - left.share)
    .slice(0, 2);
  const coverage = profile.totalHours > 0 ? Math.min(1, profile.assignedHours / profile.totalHours) : 0;
  const sourceUrl = safeExternalUrl(profile.plan.document_url ?? profile.plan.study_plan_url ?? profile.plan.download_url);
  const activity = ACTIVITY_OPTIONS.find((option) => option.key === answers.activity);
  const requirements = admissionState.status === "ready"
    ? admissionState.data.requirementsByDirection.get(program.direction_key) ?? []
    : [];
  const requirementsCount = requirements.length;
  const scoreStatus = admissionState.status === "ready" && admissionState.data.status === "ready"
    ? admissionScoreStatus(requirements, applicantScores)
    : null;
  const admissionStatus = admissionState.status === "loading"
    ? "загружаем условия"
    : admissionState.status === "unavailable" || admissionState.data.status === "unavailable"
      ? "условия не загружены"
      : scoreStatus === "no-requirements"
        ? "недостаточно данных"
        : scoreStatus === "no-scores"
          ? "баллы не добавлены"
          : scoreStatus === "passed-all"
            ? "показанные минимумы пройдены"
            : scoreStatus === "passed-some"
              ? "один из наборов минимумов пройден"
              : scoreStatus === "failed-all"
                ? "показанные минимумы не пройдены"
                : "недостаточно баллов для сверки";
  const admissionNote = admissionState.status === "loading"
    ? "Проверка опубликованных минимумов отдельно от подбора и не является прогнозом зачисления."
    : admissionState.status === "unavailable" || admissionState.data.status === "unavailable"
      ? "Не удалось получить опубликованные условия. Подбор учебных направлений работает отдельно."
      : scoreStatus === "no-requirements"
        ? "Для направления не нашлись опубликованные минимумы в подключённом архиве."
        : scoreStatus === "no-scores"
          ? `Опубликовано ${requirementsCount} ${russianPlural(requirementsCount, ["набор условий поступления", "набора условий поступления", "наборов условий поступления"])}. Открой условия направления, чтобы посмотреть предметы и минимальные баллы. Порядок рекомендаций от баллов не зависит.`
          : scoreStatus === "incomplete"
            ? "Сверяем сохранённые баллы из профиля. Для полного результата не хватает допустимых оценок от 0 до 100. Эта проверка не меняет подбор."
            : "Сверены сохранённые баллы из профиля. Выполнение минимума не гарантирует зачисление и не меняет порядок рекомендаций.";

  return (
    <article className={`${styles.recommendationCard} ${rank === 1 ? styles.featured : ""}`}>
      <div className={styles.recommendationTop}>
        <span className={styles.recommendationRank}>{alternative ? `АЛЬТЕРНАТИВА ${rank - 3}` : `ВАРИАНТ ${String(rank).padStart(2, "0")}`}</span>
        <span className={styles.recommendationCode}>{program.code || "Код не указан"}</span>
      </div>
      <h3>{program.name || "Образовательная программа"}</h3>
      <p className={styles.recommendationDirection}><DepartmentList departments={programDepartments(program)} fallback={program.directionName ? "Кафедра не подтверждена" : "Направление не указано"} className={styles.recommendationDepartment} />{program.directionName ? <><span className={styles.recommendationDirectionDivider}> · </span>{program.directionName}</> : null}</p>
      <div className={styles.fitIndex}>
        <div className={styles.fitIndexTop}><span>Индекс по учебному плану</span><strong>{Math.round(score)}<small> / 100</small></strong></div>
        <div className={styles.fitIndexTrack} aria-hidden="true"><span style={{ width: `${Math.max(0, Math.min(100, score))}%` }} /></div>
      </div>
      {profile.reviewRows > 0 ? <p className={styles.resultsMethodNote}>Категории для {formatCount(profile.reviewRows)} {russianPlural(profile.reviewRows, ["строки требуют", "строк требуют", "строк требуют"])} проверки.</p> : null}
      {matches.length > 0 ? (
        <section className={styles.recommendationReasons}>
          <h4>Интересы · доля часов</h4>
          <div className={styles.reasonBars}>
            {matches.map((match) => (
                <div className={styles.reasonBar} key={match.code}><div><span>{categories.has(match.code) ? categoryPresentation(categories.get(match.code)!).title : `Категория ${match.code}`}</span><strong>{percent(match.share)}</strong></div><span className={styles.reasonTrack} aria-hidden="true"><span style={{ width: `${Math.min(100, match.share * 100)}%` }} /></span></div>
            ))}
          </div>
        </section>
      ) : null}
      <details className={styles.recommendationData}>
        <summary>Подробнее о совпадении и поступлении</summary>
      {avoids.length > 0 ? (
        <section className={styles.recommendationReasons}>
          <h4>Проверь нежелательные темы</h4>
          <div className={styles.reasonChipList}>
            {avoids.map((avoid) => (
              <span className={`${styles.reasonChip} ${styles.avoidChip}`} key={avoid.code}>{categories.get(avoid.code)?.name ?? `Категория ${avoid.code}`} <strong>{percent(avoid.share)}</strong></span>
            ))}
          </div>
        </section>
      ) : null}

        <p>
        <strong>{formatCount(profile.totalHours)} ч</strong> в учебном плане · категория назначена для <strong>{percent(coverage)}</strong> указанных часов
        {activityFit !== null && activity ? <><br />{activity.title}: {percent(profile.activityShares[activity.key])} распределённых часов</> : null}
        {profile.reviewRows > 0 ? <><br />Jev пометил для проверки {formatCount(profile.reviewRows)} {russianPlural(profile.reviewRows, ["строку", "строки", "строк"])}; в индексе использовано опубликованное назначение.</> : null}
        {profile.reviewRows === 0 && profile.assignedRows > 0 ? <><br />Все назначенные категории этого плана отмечены как классифицированные.</> : null}
        {sourceUrl ? <><br /><a className={styles.sourceLink} href={sourceUrl} target="_blank" rel="noopener noreferrer">Оригинал учебного плана ↗</a></> : null}
        </p>
        <div><strong>{admissionStatus}</strong><p>{admissionNote}</p>
        <Link viewTransition to={`/programs?direction=${encodeURIComponent(program.directionCode ?? "")}`}>Все условия направления ↗</Link>
        </div>
      </details>
      <div className={styles.recommendationActions}>
        <Link viewTransition className={`${styles.button} ${styles.buttonSecondary}`} to={programPath(program)}>О программе ↗</Link>
        <ComparisonMorph selected={selected} label={selected ? "Добавлено ✓" : "В сравнение"} onToggle={() => onToggleComparison(program.external_key, selected)} />
      </div>
    </article>
  );
}
