# Quant Terminal — 前端

React 19 + TypeScript + Vite。启动步骤、整体架构、鉴权模式见根目录 [`README.md`](../README.md);系统设计见 [`docs/DESIGN.md`](../docs/DESIGN.md)。

```bash
npm ci
npm run dev      # http://localhost:5173
npm run test     # vitest
npm run build    # tsc -b && vite build
npm run lint      # oxlint
```

`VITE_API_BASE_URL` 是构建期常量(Vite 环境变量不在运行期读取),本地开发在 `.env.local` 里配置,默认指向 `http://localhost:8000`。
