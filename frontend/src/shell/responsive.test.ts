// 只把 node 的类型引进这一个文件,而不是加进 `tsconfig.app.json` 的
// `types`——那会让整个前端都能引用 node 全局变量,对一个跑在浏览器里的
// 应用是个不该开的口子。
/// <reference types="node" />
import { describe, expect, it } from "vitest";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";

// 这里必须真的读源文件,不能走 `import.meta.glob(..., "?raw")`:vitest
// 默认 `css: false`,CSS 走的是它自己那条处理链,`?raw` 拿回来的是空串
// ——测试会全绿而什么都没检查过。
const SRC = join(import.meta.dirname, "..");
const RESPONSIVE = readFileSync(join(SRC, "shell", "responsive.css"), "utf8");

function allCss(): string {
  const parts: string[] = [];
  const walk = (dir: string): void => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const path = join(dir, entry.name);
      if (entry.isDirectory()) walk(path);
      else if (entry.name.endsWith(".css") && entry.name !== "responsive.css") {
        parts.push(readFileSync(path, "utf8"));
      }
    }
  };
  walk(SRC);
  return parts.join("\n");
}

/** responsive.css 里被覆盖的那些类名。 */
function overriddenClasses(): string[] {
  const names = new Set<string>();
  // 只看选择器部分(`{` 之前),避免把属性值里的东西当成类名。
  for (const chunk of RESPONSIVE.split("{")) {
    for (const match of chunk.matchAll(/\.([a-z][a-z0-9-]*)/g)) names.add(match[1]);
  }
  return [...names];
}

describe("responsive.css", () => {
  it("**覆盖的每个类名都真实存在于某个组件的 CSS 里**", () => {
    // 这条测试针对的是一种不会有人报上来的坏法:某个组件把
    // `.model-form-row` 改名了,窄屏那条规则于是一声不响地不再生效——
    // 桌面上一切正常,只有手机上表单变回挤成一条,而没人会在手机上开它。
    const css = allCss();
    const missing = overriddenClasses().filter((name) => !css.includes(`.${name}`));
    expect(missing).toEqual([]);
  });

  it("**断点只有一个数字**——这正是这些规则被集中在一个文件里的理由", () => {
    // 抄成六份之后改漏一份,结果是"有的表单 620px 就换行、有的要到 580px"。
    const widths = [...RESPONSIVE.matchAll(/max-width:\s*([\d.]+)px/g)].map((m) => m[1]);
    expect(widths.length).toBeGreaterThan(0);
    expect(new Set(widths).size).toBe(1);
  });

  it("每条规则都在 @media 里——这个文件不该影响桌面", () => {
    // 漏在 @media 外面的一条规则会直接改掉桌面布局,而这个文件的读者
    // 默认它只在窄屏生效。
    const outside = RESPONSIVE.replace(/@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}/g, "");
    expect(outside).not.toMatch(/\{/);
  });
});
