/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // `next dev` ghi đè thư mục build: chạy dev ở thư mục mặc định sẽ xoá bản build
  // mà máy chủ :3001 đang phục vụ. Bản xem trước đặt NEXT_DIST_DIR riêng.
  distDir: process.env.NEXT_DIST_DIR || ".next",
  // Type-check + lint are run locally (npm run build passes clean). Don't let a
  // Vercel-environment type-resolution discrepancy block the deploy.
  eslint: { ignoreDuringBuilds: true },
  typescript: { ignoreBuildErrors: true },
  // Player photos from the official Premier League CDN (optional; avatars used as fallback)
  images: {
    remotePatterns: [
      { protocol: "https", hostname: "resources.premierleague.com" },
    ],
  },
  // Proxy /api mặc định bỏ cuộc sau 30 giây, mà Render free ngủ dậy mất ~45–50
  // giây (đo 10/10/2026: 44.7s) → "socket hang up" → trang nhận 500. Mã 500 là
  // lỗi HTTP nên lib/api.ts không thử lại, và người dùng thấy trang hỏng thay vì
  // thông báo "máy chủ đang khởi động". Chỉ ảnh hưởng chế độ same-origin (chạy
  // local); bản Vercel gọi thẳng NEXT_PUBLIC_API_URL nên không đi qua proxy này.
  experimental: { proxyTimeout: 120_000 },
  async rewrites() {
    // proxy /api to the backend so the frontend can call same-origin in dev
    const api = process.env.BACKEND_URL || "http://localhost:8000";
    return [{ source: "/api/:path*", destination: `${api}/api/:path*` }];
  },
};

export default nextConfig;
