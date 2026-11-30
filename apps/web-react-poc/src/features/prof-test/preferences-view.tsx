import { russianPlural } from "@/features/catalog/model";
import type { ProfTestData } from "./api";
import type { RankedCareerProfile, SubjectCategory } from "./model";
import { ACTIVITY_OPTIONS, NO_ACTIVITY, NO_AVOID, PAIR_CHOICES, UNKNOWN_INTEREST } from "./model";
import type { FlowState } from "./session";
import { categoryPresentation } from "./presentation";
import { ProgramResults } from "./program-results";
import styles from "./prof-test.module.css";

export function PreferencesView({
  data,
  flow,
  ranked,
  hasSignal,
  categories,
  comparisonKeys,
  onToggleComparison,
  onBack,
}: {
  readonly data: ProfTestData;
  readonly flow: FlowState;
  readonly ranked: readonly RankedCareerProfile[];
  readonly hasSignal: boolean;
  readonly categories: ReadonlyMap<string, SubjectCategory>;
  readonly comparisonKeys: readonly string[];
  readonly onToggleComparison: (key: string, selected: boolean) => boolean | void;
  readonly onBack: () => void;
}) {
  const answers = flow.answers;
  const interestLabels = answers.interests
    .filter((code) => code !== UNKNOWN_INTEREST)
    .map((code) => categories.get(code))
    .filter((category): category is SubjectCategory => Boolean(category))
    .map((category) => categoryPresentation(category).title);
  const interestValue = answers.interests.includes(UNKNOWN_INTEREST)
    ? "Пока трудно выбрать — интересы уточнялись в сравнениях"
    : interestLabels.join(" · ") || "Интересы не выбраны";
  const activity = ACTIVITY_OPTIONS.find((option) => option.key === answers.activity);
  const activityValue = activity?.title
    ?? (answers.activity === NO_ACTIVITY ? "Не уверен — пропустить" : "Формат занятий без предпочтения");
  const avoidLabels = answers.avoid
    .filter((code) => code !== NO_AVOID)
    .map((code) => categories.get(code)?.name ?? `Категория ${code}`);
  const avoidValue = answers.avoid.includes(NO_AVOID)
    ? "Готов попробовать всё"
    : avoidLabels.join(" · ") || "Не выбрано — это необязательный вопрос";
  const comparisons = answers.comparisons.map((answer, index) => ({
    key: `${answer.left}:${answer.right}:${index}`,
    left: categories.get(answer.left)?.name ?? answer.left,
    right: categories.get(answer.right)?.name ?? answer.right,
    choice: PAIR_CHOICES.find((choice) => choice.value === answer.value)?.title ?? "Без предпочтения",
  }));

  return (
    <section id="prof-preferences-view" className={styles.preferencesView} tabIndex={-1} aria-labelledby="preferences-view-title">
      <header className={styles.preferencesViewHead}>
        <button className={styles.backButton} type="button" onClick={onBack}>
          <span aria-hidden="true">←</span> Назад к рекомендациям
        </button>
        <p className={styles.sectionKicker}>ПОЛНЫЙ РЕЗУЛЬТАТ</p>
        <h2 id="preferences-view-title">Твои предпочтения</h2>
        <p>Ответы этого прохождения и полный каталог программ. Список можно искать, он сохраняет ранжирование по учебным планам и показывает программы без оценки отдельно.</p>
      </header>

      <div className={styles.preferencesAnswers} aria-label="Ответы этого прохождения">
        <article className={styles.preferencesAnswer}>
          <h3>Интересы</h3>
          <p>{interestValue}</p>
        </article>
        <article className={styles.preferencesAnswer}>
          <h3>Формат учёбы</h3>
          <p>{activityValue}</p>
          {activity ? <small>{activity.detail}</small> : null}
        </article>
        <article className={styles.preferencesAnswer}>
          <h3>Изучать меньше</h3>
          <p>{avoidValue}</p>
        </article>
        <article className={styles.preferencesAnswer}>
          <h3>Уточняющие сравнения</h3>
          {comparisons.length ? (
            <ul>
              {comparisons.map((comparison) => (
                <li key={comparison.key}>
                  <span>{comparison.choice}</span>
                  <small>{comparison.left} · {comparison.right}</small>
                </li>
              ))}
            </ul>
          ) : <p>Сравнений не было.</p>}
        </article>
      </div>

      <p className={styles.preferencesCount}>
        Учтено {ranked.length} {russianPlural(ranked.length, ["программа", "программы", "программ"])} с учебным планом
        {data.programs.length > ranked.length ? ` · ещё ${data.programs.length - ranked.length} ${russianPlural(data.programs.length - ranked.length, ["программа", "программы", "программ"])} без оценки` : ""}.
      </p>

      <ProgramResults
        key={`${data.releaseKey}:${answers.comparisons.length}`}
        data={data}
        ranked={ranked}
        hasSignal={hasSignal}
        comparisonKeys={comparisonKeys}
        onToggleComparison={onToggleComparison}
        heading="Все программы"
        description="Полный каталог с поиском. Программы с учебным планом расположены по совпадению с ответами; программы без подтверждённого плана показаны отдельно без оценки."
      />
    </section>
  );
}
