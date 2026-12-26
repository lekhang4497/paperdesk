// Loaded before the page is drawn, so that a dark page does not flash white. Inline scripts are blocked by the page's policy.
// Until somebody presses the button in the sidebar, the theme follows the system.
try {
  const chosen = localStorage.getItem('paperdesk.theme');
  if (chosen === 'dark' || (!chosen && matchMedia('(prefers-color-scheme: dark)').matches)) document.documentElement.dataset.theme = 'dark';
  if (localStorage.getItem('paperdesk.sidebar') === 'collapsed') document.documentElement.dataset.sidebar = 'collapsed';
} catch (e) { /* storage is switched off: the light theme is fine */ }
