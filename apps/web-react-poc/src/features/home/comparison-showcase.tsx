import { useEffect, useState } from "react";
import CardSwap, { Card } from "@/shared/ui/card-swap";
import styles from "./comparison-showcase.module.css";

const ACTIVE_CARD_KEY = "home-comparison-active-card";
const readActiveCard = () => {
  try {
    const saved = window.sessionStorage.getItem(ACTIVE_CARD_KEY);
    const index = Number(saved);
    return { index: Number.isInteger(index) && index >= 0 && index < 4 ? index : 0, restored: saved !== null };
  } catch {
    return { index: 0, restored: false };
  }
};
const saveActiveCard = (index: number) => {
  try { window.sessionStorage.setItem(ACTIVE_CARD_KEY, String(index)); } catch { /* Storage can be unavailable in restricted browsers. */ }
};

const PREVIEWS = [
  { title: "Пройди профтест", asset: "home-preview-test", description: "Три лучшие рекомендации для примера ответов профтеста" },
  { title: "Куда уходит учебное время", asset: "home-original-1", description: "Распределение часов учебного плана" },
  { title: "Изучи каталог", asset: "home-preview-catalog-dark", description: "Две карточки образовательных программ из каталога" },
  { title: "Ознакомься с программой подробнее", asset: "home-preview-details", description: "Страница программы с диаграммой учебной нагрузки" },
];
const CARDS = PREVIEWS.map(({ title, asset, description }) => <Card customClass={styles.imageCard ?? ""} key={title}>
  <picture>
    <source media="(max-width: 600px)" srcSet={`/assets/${asset}-mobile.png`} />
    <img src={`/assets/${asset}-desktop.png`} alt={title + ". " + description} width={900} height={560} draggable={false} decoding="async" />
  </picture>
</Card>);

export default function ComparisonShowcase() {
  const [deckState] = useState(readActiveCard);
  const [narrow, setNarrow] = useState(() => typeof window !== "undefined" && window.matchMedia("(max-width: 600px)").matches);
  const [reducedMotion, setReducedMotion] = useState(() => typeof window !== "undefined" && window.matchMedia("(prefers-reduced-motion: reduce)").matches);

  useEffect(() => {
    const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const size = window.matchMedia("(max-width: 600px)");
    const updateMotion = () => setReducedMotion(motion.matches);
    const updateSize = () => setNarrow(size.matches);
    motion.addEventListener("change", updateMotion);
    size.addEventListener("change", updateSize);
    return () => { motion.removeEventListener("change", updateMotion); size.removeEventListener("change", updateSize); };
  }, []);

  return <CardSwap className={styles.stack ?? ""} width={narrow ? 600 : 900} height={narrow ? 600 : 560} cardDistance={narrow ? 10 : 35} verticalDistance={narrow ? 24 : 36} depth={narrow ? 24 : 42} skewAmount={6} visibleCards={4} initialIndex={deckState.index} onChange={saveActiveCard} intro={!deckState.restored} delay={6000} speed={1} bounce={0.35} parallax={0.5} hoverSpread={0.12} dim={0.5} cardRadius={18} theme="dark" renderAtDisplaySize autoplay={!reducedMotion} pauseOnHover={!narrow} draggable interactive>
    {CARDS}
  </CardSwap>;
}
