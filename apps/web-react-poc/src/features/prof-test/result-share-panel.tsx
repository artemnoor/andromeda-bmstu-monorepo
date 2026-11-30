import { useEffect, useRef, useState } from "react";
import QRCode from "qrcode";
import type { PdfReport } from "@/shared/sharing/report-model";
import styles from "./result-share.module.css";

export type ResultShareStatus =
  | { readonly status: "saving" }
  | { readonly status: "ready"; readonly link: string }
  | { readonly status: "error"; readonly message: string; readonly retryable: boolean };

export function ResultSharePanel({
  state,
  onRetry,
  getReport,
}: {
  readonly state: ResultShareStatus;
  readonly onRetry: () => void;
  readonly getReport: () => Promise<PdfReport>;
}) {
  const [qrSource, setQrSource] = useState("");
  const [qrFailed, setQrFailed] = useState(false);
  const [message, setMessage] = useState("");
  const [pdfBusy, setPdfBusy] = useState(false);
  const fieldRef = useRef<HTMLInputElement>(null);
  const link = state.status === "ready" ? state.link : "";

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      if (!link) {
        if (!cancelled) {
          setQrSource("");
          setQrFailed(false);
        }
        return;
      }
      try {        const svg = await QRCode.toString(link, {
          type: "svg",
          errorCorrectionLevel: "M",
          margin: 1,
          width: 220,
          color: { dark: "#171717", light: "#ffffff" },
        });
        if (!cancelled) {
          setQrSource(`data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`);
          setQrFailed(false);
        }
      } catch {
        if (!cancelled) setQrFailed(true);
      }
    })();
    return () => { cancelled = true; };
  }, [link]);

  async function copyLink() {
    if (!link) return;
    let copied = false;
    try {
      await navigator.clipboard.writeText(link);
      copied = true;
    } catch { /* HTTP pages and browsers without Clipboard API fall back to selection. */ }
    if (!copied) {
      const field = fieldRef.current;
      if (field) {
        const focused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
        field.focus();
        field.select();
        try { copied = document.execCommand("copy"); } catch { copied = false; }
        focused?.focus({ preventScroll: true });
      }
    }
    setMessage(copied
      ? "Ссылка скопирована. Открой её на другом устройстве."
      : "Ссылка выделена — скопируй её вручную.");
  }

  async function downloadPdf() {
    if (pdfBusy) return;
    setPdfBusy(true);
    setMessage("Готовим PDF…");
    try {
      const { downloadReport } = await import("@/shared/sharing/download-report");
      await downloadReport(await getReport());
      setMessage("PDF готов. Файл передан браузеру для скачивания.");
    } catch {
      setMessage("Не получилось создать PDF. Попробуй ещё раз.");
    } finally {
      setPdfBusy(false);
    }
  }

  return (
    <section className={styles.panel} aria-labelledby="result-share-title" data-qa="result-share">
      <header className={styles.head}>
        <p className={styles.kicker}>ССЫЛКА НА РЕЗУЛЬТАТ</p>
        <h2 className={styles.heading} id="result-share-title">Сохранить результат</h2>
        <p className={styles.description}>
          Короткая ссылка откроет сохранённые рекомендации на другом устройстве без входа в аккаунт.
          Имя, email и баллы не сохраняются.
        </p>
      </header>

      {state.status === "saving" ? (
        <p className={styles.status} role="status" aria-live="polite">Сохраняем результат и готовим ссылку…</p>
      ) : null}

      {state.status === "error" ? (
        <div className={styles.errorBox} role="status">
          <p>{state.message}</p>
          <p className={styles.errorHint}>Результаты ниже доступны полностью. Ссылку можно попробовать сохранить ещё раз.</p>
          {state.retryable ? <button className={styles.button} type="button" onClick={onRetry}>Повторить сохранение</button> : null}
        </div>
      ) : null}

      {state.status === "ready" ? (
        <div className={styles.readyGrid}>
          <div className={styles.qrColumn}>
            {qrSource && !qrFailed ? (
              <img className={styles.qrImage} src={qrSource} width={220} height={220} alt="QR-код со ссылкой на сохранённый результат" />
            ) : (
              <p className={styles.qrFallback} role="status">
                {qrFailed ? "QR-код не удалось построить. Используй ссылку ниже." : "Готовим QR-код…"}
              </p>
            )}
            <p className={styles.qrCaption}>QR-код содержит ту же ссылку. Результат увидит любой, у кого есть ссылка.</p>
          </div>
          <div className={styles.linkColumn}>
            <label className={styles.label} htmlFor="result-share-link">Ссылка на сохранённый результат</label>
            <div className={styles.linkRow}>
              <input
                ref={fieldRef}
                className={styles.link}
                id="result-share-link"
                readOnly
                value={link}
                onFocus={(event) => event.currentTarget.select()}
              />
              <button className={styles.buttonPrimary} type="button" onClick={() => void copyLink()}>Скопировать ссылку</button>
            </div>
            <p className={styles.caption}>
              Снимок привязан к выпуску учебных планов, по которому пройден тест. При новом выпуске
              рекомендации не пересчитываются.
            </p>
          </div>
        </div>
      ) : null}

      <div className={styles.actions}>
        <button className={styles.button} type="button" onClick={() => void downloadPdf()} disabled={pdfBusy} aria-busy={pdfBusy}>
          {pdfBusy ? "Готовим PDF…" : "Скачать PDF"}
        </button>
      </div>
      {message ? <p className={styles.status} role="status" aria-live="polite">{message}</p> : null}
    </section>
  );
}
