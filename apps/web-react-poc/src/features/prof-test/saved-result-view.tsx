import { Link } from "react-router";
import { programPath } from "@/features/catalog/program-path";
import { DepartmentList } from "@/shared/ui/department-badge";
import type { ResultRecommendation, ResultSnapshot } from "./result-share";
import styles from "./prof-test.module.css";
import shareStyles from "./result-share.module.css";

function percent(share: number): string {
  return `${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 }).format(share * 100)}%`;
}

function shortRelease(releaseKey: string): string {
  return releaseKey.length > 32 ? `${releaseKey.slice(0, 16)}…${releaseKey.slice(-8)}` : releaseKey;
}

export function SavedResultView({
  snapshot,
  onRestart,
}: {
  readonly snapshot: ResultSnapshot;
  readonly onRestart: () => void;
}) {
  const preferences = snapshot.preferences;
  const interestText = preferences.interests.map((item) => item.title).join(" · ");
  return (
    <section className={styles.results} aria-labelledby="saved-results-title">
      <header className={styles.resultsIntro}>
        <div>
          <p className={styles.sectionKicker}>СОХРАНЁННЫЙ РЕЗУЛЬТАТ</p>
          <h2 id="saved-results-title">Твои рекомендации</h2>
          <p>
            Снимок по выпуску <span title={snapshot.releaseKey}>{shortRelease(snapshot.releaseKey)}</span>.
            Порядок, оценки и причины сохранены и не пересчитываются по текущему выпуску.
          </p>
        </div>
        <div className={styles.resultsTotal}>
          <strong>{snapshot.rankedProgramCount}</strong>
          <span>программ в сохранённом рейтинге</span>
        </div>
      </header>

      <section className={styles.preferencesCard} aria-labelledby="saved-preferences-title">
        <div className={styles.preferencesCardCopy}>
          <h3 id="saved-preferences-title">Твои предпочтения</h3>
          <p>{interestText || "Интересы уточнялись в сравнениях"}</p>
          <p>{preferences.activity?.title ?? "Формат занятий без предпочтения"}</p>
          {preferences.avoid.length ? <p>Хочется меньше: {preferences.avoid.map((item) => item.title).join(" · ")}</p> : null}
        </div>
      </section>

      {snapshot.recommendations.length > 0 ? (
        <div className={styles.resultsGrid}>
          {snapshot.recommendations.map((recommendation) => (
            <SavedRecommendationCard
              key={recommendation.programKey}
              recommendation={recommendation}
              activityTitle={preferences.activity?.title ?? null}
            />
          ))}
        </div>
      ) : (
        <p className={styles.resultsMethodNote} role="status">
          В сохранённом снимке нет персональных рекомендаций — были выбраны нейтральные ответы.
        </p>
      )}

      {snapshot.otherPrograms.length > 0 ? (
        <details className={shareStyles.otherPrograms}>
          <summary>Остальные программы из сохранённого рейтинга · {snapshot.otherPrograms.length}</summary>
          <p className={shareStyles.otherHint}>
            Компактный список без полных карточек. Порядок и оценки взяты из снимка, а не из текущего выпуска.
          </p>
          <ol className={shareStyles.otherList}>
            {snapshot.otherPrograms.map((program) => (
              <li className={shareStyles.otherRow} key={program.programKey}>
                <span className={shareStyles.otherCode}>{program.code}</span>
                <Link
                  className={shareStyles.otherName}
                  to={programPath({ code: program.code, external_key: program.programKey })}
                >
                  {program.name}
                </Link>
                <span className={shareStyles.otherScore}>{program.score} / 100</span>
              </li>
            ))}
          </ol>
        </details>
      ) : null}

      <footer className={styles.resultsFooter}>
        <button className={`${styles.button} ${styles.buttonBlue} ${styles.restartPrimary}`} type="button" onClick={onRestart}>
          Пройти тест заново
        </button>
      </footer>
    </section>
  );
}

function SavedRecommendationCard({ recommendation, activityTitle }: { readonly recommendation: ResultRecommendation; readonly activityTitle: string | null }) {
  const { rank, alternative } = recommendation;
  return (
    <article className={`${styles.recommendationCard} ${rank === 1 ? styles.featured : ""}`}>
      <div className={styles.recommendationTop}>
        <span className={styles.recommendationRank}>{alternative ? `АЛЬТЕРНАТИВА ${rank - 3}` : `ВАРИАНТ ${String(rank).padStart(2, "0")}`}</span>
        <span className={styles.recommendationCode}>{recommendation.code}</span>
      </div>
      <h3>{recommendation.name}</h3>
      <p className={styles.recommendationDirection}>
        <DepartmentList departments={recommendation.departments} className={styles.recommendationDepartment} />
        {recommendation.directionName ? <><span className={styles.recommendationDirectionDivider}> · </span>{recommendation.directionName}</> : null}
      </p>
      <div className={styles.fitIndex}>
        <div className={styles.fitIndexTop}>
          <span>Индекс по учебному плану</span>
          <strong>{recommendation.score}<small> / 100</small></strong>
        </div>
        <div className={styles.fitIndexTrack} aria-hidden="true">
          <span style={{ width: `${Math.max(0, Math.min(100, recommendation.score))}%` }} />
        </div>
        <span className={styles.fitIndexCaption}>Сохранённая оценка на момент прохождения.</span>
        {recommendation.activityShare !== null && activityTitle ? (
          <span className={styles.fitIndexCaption}>
            {activityTitle}: {percent(recommendation.activityShare)} распределённых часов
          </span>
        ) : null}
      </div>
      {recommendation.reviewRows > 0 ? (
        <p className={styles.resultsMethodNote}>
          Категории для {recommendation.reviewRows} строк требовали проверки на момент снимка.
        </p>
      ) : null}
      {recommendation.reasons.length > 0 ? (
        <section className={styles.recommendationReasons}>
          <h4>Интересы · доля часов</h4>
          <div className={styles.reasonBars}>
            {recommendation.reasons.map((reason) => (
              <div className={styles.reasonBar} key={reason.code}>
                <div><span>{reason.title}</span><strong>{percent(reason.share)}</strong></div>
                <span className={styles.reasonTrack} aria-hidden="true">
                  <span style={{ width: `${Math.min(100, reason.share * 100)}%` }} />
                </span>
              </div>
            ))}
          </div>
        </section>
      ) : null}
      {recommendation.avoids.length > 0 ? (
        <section className={styles.recommendationReasons}>
          <h4>Проверь нежелательные темы</h4>
          <div className={styles.reasonChipList}>
            {recommendation.avoids.map((avoid) => (
              <span className={`${styles.reasonChip} ${styles.avoidChip}`} key={avoid.code}>
                {avoid.title} <strong>{percent(avoid.share)}</strong>
              </span>
            ))}
          </div>
        </section>
      ) : null}
      <div className={styles.recommendationActions}>
        <Link
          viewTransition
          className={`${styles.button} ${styles.buttonSecondary}`}
          to={programPath({ code: recommendation.code, external_key: recommendation.programKey })}
        >
          О программе ↗
        </Link>
      </div>
    </article>
  );
}
