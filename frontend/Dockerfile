# 静态 SPA(见 src/App.tsx——没有路由库,标签页切换是纯 state,不需要
# nginx 做"任意路径都回退到 index.html"那种 SPA 路由 fallback 配置)。
FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
# Vite 环境变量在构建期被打进产物,不是运行期读取——镜像必须知道浏览器
# 访问后端时该用哪个 URL。默认值假设后端端口发布到宿主机 8000
# (docker-compose.yml 的默认值),自定义部署时用 --build-arg 覆盖。
ARG VITE_API_BASE_URL=http://localhost:8000
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
RUN npm run build

# `-unprivileged` 变体专为非 root 运行设计(默认用户已经是 nginx,监听
# 8080 而不是 80——普通用户绑不了 1024 以下的端口),不需要自己再手动
# `USER`/改监听端口踩坑,直接换基础镜像最省事。
FROM nginxinc/nginx-unprivileged:1.27-alpine
COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
    # **必须写 127.0.0.1,不能写 localhost。** 容器的 /etc/hosts 里 localhost
    # 同时解析到 127.0.0.1 和 ::1,wget 会先试 IPv6;而 nginx 这份配置只监听
    # IPv4,于是健康检查永远 "Connection refused",容器一直是 unhealthy——
    # 而它其实好好地在提供服务(宿主机访问映射端口返回 200)。
    CMD wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1
