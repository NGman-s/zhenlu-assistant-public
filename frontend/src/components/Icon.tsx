const paths = {
  home: "M3 10 12 3l9 7M5 9v12h5v-7h4v7h5V9",
  plus: "M12 5v14M5 12h14",
  workspace: "M3 5h18v15H3zM3 10h18M10 10v10",
  records: "M7 3h10l3 3v15H7zM4 6v15M10 10h7M10 14h7M10 18h4",
  template: "M4 4h16v16H4zM4 9h16M9 9v11M9 14h11",
  settings: "M4 6h16M4 12h16M4 18h16M8 3v6M16 9v6M10 15v6",
  menu: "M4 6h16M4 12h16M4 18h16",
  text: "M6 3h9l4 4v14H6zM14 3v5h5M9 12h7M9 16h7",
  mic: "M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM6 10v2a6 6 0 0 0 12 0v-2M12 18v3M9 21h6",
  check: "m5 12 4 4L19 6",
  search: "M10.5 3a7.5 7.5 0 1 0 0 15 7.5 7.5 0 0 0 0-15ZM16 16l5 5",
  up: "m6 15 6-6 6 6",
  down: "m6 9 6 6 6-6",
  close: "m6 6 12 12M18 6 6 18",
  arrow: "M4 12h16m-6-6 6 6-6 6",
  spark: "m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5Z",
} as const;

export function Icon({ name }: { name: keyof typeof paths }) {
  return <svg className="ui-icon" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false"><path d={paths[name]} /></svg>;
}
