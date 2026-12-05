/** Tea-leaf logo and product name. */
export function BrandMark() {
  return (
    <div className="flex items-center gap-2.5">
      <svg width="34" height="34" viewBox="0 0 34 34" aria-hidden="true">
        <rect width="34" height="34" rx="9" fill="var(--primary)" />
        <path d="M10 22c0-7 5-12 14-12 0 9-5 14-12 14l-2 2" fill="none" stroke="#E7F3EE" strokeWidth="2" strokeLinecap="round" />
        <path d="M12 22c3-3 6-5 9-7" fill="none" stroke="#E7F3EE" strokeWidth="1.6" strokeLinecap="round" />
      </svg>
      <div className="leading-tight">
        <div className="text-base font-extrabold">Cha-Bagan</div>
        <div className="text-[13px] text-muted-foreground">Incident Desk</div>
      </div>
    </div>
  );
}
