import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { DepartmentCode, DepartmentList, departmentFamily, departmentPalette } from "@/shared/ui/department-badge";

afterEach(cleanup);

describe("department colour resolver", () => {
  it("maps a department code to one stable family colour by letter prefix", () => {
    expect(departmentFamily("ИУ9")).toBe("ИУ");
    expect(departmentFamily("ИБМ3")).toBe("ИБМ");
    expect(departmentFamily("ФН11")).toBe("ФН");
    expect(departmentPalette("ИУ9").color).toBe(departmentPalette("ИУ5").color);
    expect(departmentPalette("ИУ9").color).not.toBe(departmentPalette("ФН11").color);
  });

  it("keeps unknown or missing data neutral and readable", () => {
    expect(departmentFamily(null)).toBeNull();
    expect(departmentFamily("  ")).toBeNull();
    expect(departmentPalette(null).family).toBe("unknown");
    expect(departmentPalette("XX1").family).toBe("unknown");
    render(<DepartmentCode code={null} />);
    expect(screen.getByText("Кафедра не подтверждена")).toBeInTheDocument();
  });

  it("renders the same code and name identity with a coloured family marker", () => {
    render(<DepartmentList departments={[{ code: "ИУ9", name: "Теоретическая информатика" }, { code: null, name: null }]} />);
    expect(screen.getByText("ИУ9").parentElement).toHaveAttribute("data-department-family", "ИУ");
    expect(screen.getByText("Теоретическая информатика")).toBeVisible();
  });
});
