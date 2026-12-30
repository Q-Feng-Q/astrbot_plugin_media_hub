/* 面板使用本地线性图标，不向外部服务加载图标或字体。 */
const symbols = {
  search: 'M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0ZM16 16l5 5',
  close: 'm6 6 12 12M6 18 18 6',
  menu: 'M3 6h18M3 12h18M3 18h18',
  save: 'M5 3h11l5 5v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM8 3v6h7V3M7 21v-7h10v7',
  undo: 'M9 5 4 10l5 5M4 10h10a6 6 0 0 1 6 6v2',
  refresh: 'M20 11a8 8 0 0 0-14-5L3 9m0-5v5h5M4 13a8 8 0 0 0 14 5l3-3m0 5v-5h-5',
  grid: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
  trigger: 'm14 2-11 12h8l-1 8 11-12h-8z',
  message: 'M7 18H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-7l-5 3zM7 9h10M7 13h6',
  shield: 'm12 3-8 3v5q0 7 8 10 8-3 8-10V6zM9 12l2 2 4-5',
  gauge: 'M3 18a10 10 0 1 1 18 0ZM12 14l5-6M6 12h1m5-7v1m6 6h1',
  ai: 'm10 4 2.4 6L18 12l-5.6 2L10 20l-2.4-6L2 12l5.6-2zM19 2v6m-3-3h6m-3 11v4m-2-2h4',
  tv: 'M5 7h14q2 0 2 2v9q0 2-2 2H5q-2 0-2-2V9q0-2 2-2ZM7 3l4 4m6-4-4 4M8 12v3m8-3v3',
  chat: 'M13 15H8l-4 3 1-4a6 6 0 1 1 10-6M16 10a5 5 0 0 0 0 10h2l3 1-1-3a5 5 0 0 0-4-8Z',
  game: 'M8 6h8q4 0 5 7l1 4q-1 4-5 1l-2-2H9l-2 2q-4 3-5-1l1-4q1-7 5-7ZM6 11h4M8 9v4m7-1h.2m2.5-2h.2',
  picture: 'M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM3 17l5-5 4 4 4-5 5 5M16 7h.1',
  download: 'M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4',
  globe: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM3 12h18M12 3q-8 9 0 18 8-9 0-18Z',
  relay: 'M3 8h17l-4-4m5 12H4l4 4',
  tune: 'M3 6h4m5 0h9M3 12h11m5 0h2M3 18h4m5 0h9M7 4h5v4H7zm7 6h5v4h-5zm-7 6h5v4H7z',
  down: 'm6 9 6 6 6-6',
  right: 'm9 6 6 6-6 6',
  info: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 11v5m0-9v.2',
  check: 'm5 12 4 4L19 6',
  send: 'M3 4l18 8-18 8 3-8zM6 12h15',
  single: 'M3 4h14v6H3zm4 10h14v6H7z',
  merge: 'M3 16V5q0-2 2-2h11M8 8h13v13H8zM11.5 12h6m-6 4h4',
  auto: 'M4 5h5v5H4zm11 9h5v5h-5zM9 7h5a3 3 0 0 1 3 3v4M7 10v4a3 3 0 0 0 3 3h1',
  music: 'M14 4v11a4 4 0 1 1-4-4m4-7q1 5 6 5',
  camera: 'M5 10h8q2 0 2 2v6q0 2-2 2H5q-2 0-2-2v-6q0-2 2-2ZM15 14l6-3v9l-6-3M9 6a2 2 0 1 1-4 0 2 2 0 0 1 4 0ZM15 6a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z',
  play: 'M12 21a9 9 0 1 1 0-18 9 9 0 1 1 0 18ZM10 8l6 4-6 4Z',
  star: 'M12 3l2.9 5.9L21.5 10l-4.8 4.6 1.2 6.5-5.9-3.2-5.9 3.2 1.2-6.5L2.5 10l6.6-1.1z',
  eye: 'M2 12S6 5 12 5s10 7 10 7-4 7-10 7S2 12 2 12Zm13 0a3 3 0 1 1-6 0 3 3 0 1 1 6 0',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7v5l3 2',
  file: 'M5 3h9l5 5v13H5zM14 3v5h5M9 12h6M9 16h4',
  batch: 'M3 5l2 2 4-4m2 3h10M3 12l2 2 4-4m2 3h10M3 19l2 2 4-4m2 3h10',
  test: 'M9 3h6M10 3v6l-6 10a1.5 1.5 0 0 0 1 2h14a1.5 1.5 0 0 0 1-2L14 9V3M7 14h10',
  help: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM9.5 9a2.5 2.5 0 1 1 4 2l-1.5 1.3V14M12 17h.01',
  lock: 'M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 14v3',
};

function icon(name, size = 18) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="${symbols[name] || symbols.grid}"/></svg>`;
}
