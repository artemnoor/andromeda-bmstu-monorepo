import type { CSSProperties, ReactNode } from "react";
import styles from "./department-badge.module.css";

export interface DepartmentIdentity {
  readonly code?: string | null;
  readonly name?: string | null;
}

interface DepartmentPalette {
  readonly family: string;
  readonly color: string;
  readonly border: string;
  readonly soft: string;
}

/**
 * One source of truth for department-family colours. The shared palette keeps
 * the same prefix identical in the catalogue, comparison, detail page and
 * career test, while unknown or missing codes stay neutral.
 */
const DEPARTMENT_PALETTE: Readonly<Record<string, DepartmentPalette>> = {
  ИУ: { family: "ИУ", color: "#8dedf9", border: "rgb(141 237 249 / 45%)", soft: "rgb(141 237 249 / 12%)" },
  ФН: { family: "ФН", color: "#a8c0ff", border: "rgb(168 192 255 / 45%)", soft: "rgb(168 192 255 / 12%)" },
  ИБМ: { family: "ИБМ", color: "#ffd166", border: "rgb(255 209 102 / 45%)", soft: "rgb(255 209 102 / 12%)" },
  РК: { family: "РК", color: "#ffb37a", border: "rgb(255 179 122 / 45%)", soft: "rgb(255 179 122 / 12%)" },
  МТ: { family: "МТ", color: "#f7a8c9", border: "rgb(247 168 201 / 45%)", soft: "rgb(247 168 201 / 12%)" },
  СМ: { family: "СМ", color: "#9be7b0", border: "rgb(155 231 176 / 45%)", soft: "rgb(155 231 176 / 12%)" },
  БМТ: { family: "БМТ", color: "#7ee3d4", border: "rgb(126 227 212 / 45%)", soft: "rgb(126 227 212 / 12%)" },
  РЛ: { family: "РЛ", color: "#d6b4ff", border: "rgb(214 180 255 / 45%)", soft: "rgb(214 180 255 / 12%)" },
  Э: { family: "Э", color: "#ff9e9e", border: "rgb(255 158 158 / 45%)", soft: "rgb(255 158 158 / 12%)" },
  Л: { family: "Л", color: "#d6e39b", border: "rgb(214 227 155 / 45%)", soft: "rgb(214 227 155 / 12%)" },
  СГН: { family: "СГН", color: "#c9c2ff", border: "rgb(201 194 255 / 45%)", soft: "rgb(201 194 255 / 12%)" },
  ЮР: { family: "ЮР", color: "#c2cbd9", border: "rgb(194 203 217 / 45%)", soft: "rgb(194 203 217 / 12%)" },
};

const UNKNOWN_PALETTE: DepartmentPalette = {
  family: "unknown",
  color: "var(--text-muted)",
  border: "var(--line)",
  soft: "transparent",
};

export function departmentFamily(code: string | null | undefined): string | null {
  const normalized = code?.trim().toLocaleUpperCase("ru-RU").replace(/\s+/g, "") ?? "";
  return /^[А-ЯЁ]+/.exec(normalized)?.[0] ?? null;
}

export function departmentPalette(code: string | null | undefined): DepartmentPalette {
  const family = departmentFamily(code);
  return (family && DEPARTMENT_PALETTE[family]) || UNKNOWN_PALETTE;
}

function paletteStyle(palette: DepartmentPalette): CSSProperties {
  return {
    "--department-color": palette.color,
    "--department-border": palette.border,
    "--department-soft": palette.soft,
  } as CSSProperties;
}

export function DepartmentCode({
  code,
  name,
  showName = false,
  className,
}: {
  readonly code?: string | null;
  readonly name?: string | null;
  readonly showName?: boolean;
  readonly className?: string | undefined;
}) {
  const trimmedCode = code?.trim() ?? "";
  const trimmedName = name?.trim() ?? "";
  const palette = departmentPalette(trimmedCode);
  return (
    <span
      className={[styles.identity, className].filter(Boolean).join(" ")}
      style={paletteStyle(palette)}
      data-department-family={palette.family}
    >
      <span className={styles.code}>{trimmedCode || "Кафедра не подтверждена"}</span>
      {showName && trimmedName ? <span className={styles.name}>{trimmedName}</span> : null}
    </span>
  );
}

export function DepartmentList({
  departments,
  fallback = "Кафедра не подтверждена",
  showName = true,
  className,
}: {
  readonly departments: readonly DepartmentIdentity[];
  readonly fallback?: ReactNode;
  readonly showName?: boolean;
  readonly className?: string | undefined;
}) {
  const verified = departments.filter((department) => department.code?.trim() || department.name?.trim());
  if (!verified.length) return <span className={className}>{fallback}</span>;
  return (
    <span className={[styles.list, className].filter(Boolean).join(" ")}>
      {verified.map((department, index) => {
        const code = department.code?.trim() ?? "";
        const name = department.name?.trim() ?? "";
        return (
          <DepartmentCode
            key={`${code}:${name}:${index}`}
            code={code}
            name={name}
            showName={showName && Boolean(name)}
          />
        );
      })}
    </span>
  );
}
