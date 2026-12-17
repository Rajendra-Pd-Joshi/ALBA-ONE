import React from "react";
/** Lucide-style outline icons (inline SVG, no dependency). Stroke 1.75, round joins. */
function base(children: React.ReactNode) {
  return function Icon({ className = "h-5 w-5" }: { className?: string }) {
    return (
      <svg className={className} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75"
        strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">{children}</svg>
    );
  };
}
export const IconWorkspace = base(<><rect x="3" y="3" width="18" height="18" rx="4" /><path d="M3 9h18M9 21V9" /></>);
export const IconApprovals = base(<><circle cx="12" cy="12" r="9" /><path d="m8.5 12.5 2.5 2.5 5-5.5" /></>);
export const IconKnowledge = base(<><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20V4a2 2 0 0 0-2-2H6.5A2.5 2.5 0 0 0 4 4.5Z" /><path d="M4 19.5A2.5 2.5 0 0 0 6.5 22H20v-5" /></>);
export const IconOutcomes = base(<><path d="M3 12a9 9 0 1 0 3-6.7" /><path d="M3 4v5h5M12 7v5l3 2" /></>);
export const IconQuality = base(<><path d="M12 3l7 3v5c0 4.5-3 8.5-7 10-4-1.5-7-5.5-7-10V6Z" /><path d="m9 12 2 2 4-4" /></>);
export const IconSearch = base(<><circle cx="11" cy="11" r="7" /><path d="m20 20-3.8-3.8" /></>);
export const IconPlus = base(<path d="M12 5v14M5 12h14" />);
export const IconPanel = base(<><rect x="3" y="4" width="18" height="16" rx="3" /><path d="M9.5 4v16" /></>);
export const IconSun = base(<><circle cx="12" cy="12" r="4" /><path d="M12 2v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" /></>);
export const IconMoon = base(<path d="M20 13.5A8.5 8.5 0 1 1 10.5 4a7 7 0 0 0 9.5 9.5Z" />);
export const IconMonitor = base(<><rect x="3" y="4" width="18" height="12" rx="2" /><path d="M9 20h6M12 16v4" /></>);
export const IconPaperclip = base(<path d="m20 12.5-8.2 8.2a5 5 0 0 1-7-7L13 5.5a3.3 3.3 0 0 1 4.7 4.7l-8.2 8.2a1.7 1.7 0 0 1-2.4-2.4l7.4-7.4" />);
export const IconMic = base(<><rect x="9" y="3" width="6" height="11" rx="3" /><path d="M5 11a7 7 0 0 0 14 0M12 18v3" /></>);
export const IconSend = base(<path d="M12 19V5m-6 6 6-6 6 6" />);
export const IconX = base(<path d="M6 6l12 12M18 6L6 18" />);
export const IconMenu = base(<path d="M4 7h16M4 12h16M4 17h16" />);
export const IconSettings = base(<><circle cx="12" cy="12" r="3.2" /><path d="M12 2.8v3m0 12.4v3M2.8 12h3m12.4 0h3M5.5 5.5l2.1 2.1m8.8 8.8 2.1 2.1m0-13-2.1 2.1M7.6 16.4l-2.1 2.1" /></>);
