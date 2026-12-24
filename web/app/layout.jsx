import "./style.css";
export const metadata = { title: "Relay · 任务工作台" };
export default function Layout({ children }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
