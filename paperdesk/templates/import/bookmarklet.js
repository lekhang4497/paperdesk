{# The code behind the "Send to Paperdesk" bookmark. It runs on a paper's page at openreview.net, asks OpenReview's API for the
   same data the page shows (with the user's own sign-in) and hands it to Paperdesk as a form post in the same tab.

   web/imports.py fills in the address and the key, drops the lines that are only a comment, and encodes the rest. So every
   comment needs a line of its own, and every statement ends with a semicolon. #}
(async () => {
  const say = (text) => alert('Paperdesk: ' + text);
  const id = new URLSearchParams(location.search).get('id');
  if (!/(^|\.)openreview\.net$/.test(location.hostname) || location.pathname !== '/forum' || !id) {
    return say("open your paper's page on openreview.net first, then click this bookmark there.");
  }
  // A note is left over when Paperdesk was not running and the user came back to try again.
  document.getElementById('paperdesk-note')?.remove();
  const note = document.createElement('div');
  note.id = 'paperdesk-note';
  note.textContent = 'Reading this page for Paperdesk…';
  note.style.cssText = 'position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:99999;padding:10px 16px;border-radius:8px;background:#191919;color:#fff;font:14px sans-serif';
  document.body.append(note);

  const read = async (host, path) => {
    const answer = await fetch('https://' + host + '.openreview.net' + path, { credentials: 'include', headers: { Accept: 'application/json' } });
    const body = await answer.json().catch(() => ({}));
    if (!answer.ok) throw new Error(body.message || 'error ' + answer.status);
    return body;
  };
  const query = '/notes?forum=' + encodeURIComponent(id) + '&details=presentation&limit=1000';
  let api = 2, notes = [];
  try { notes = (await read('api2', query)).notes || []; } catch (error) { console.warn(error); }
  // Papers from before 2024 are in the older API.
  if (!notes.length) {
    try { notes = (await read('api', query)).notes || []; api = 1; } catch (error) { console.warn(error); }
  }
  if (!notes.length) {
    note.remove();
    return say('OpenReview did not hand over this page. Sign in there, reload the page and click the bookmark again.');
  }
  // The venue's names for its scores and stages. Useful, but not needed.
  const domain = notes.map((item) => item.domain).find(Boolean);
  const venue = domain ? await read('api2', '/groups?id=' + encodeURIComponent(domain)).catch(() => null) : null;

  // If OpenReview's page rules ever stop the form, the data is saved as a file that can be uploaded instead.
  document.addEventListener('securitypolicyviolation', (event) => {
    if (event.effectiveDirective !== 'form-action') return;
    const file = document.createElement('a');
    file.href = URL.createObjectURL(new Blob([JSON.stringify({ notes })], { type: 'application/json' }));
    file.download = 'openreview-' + id + '.json';
    file.click();
    note.remove();
    say('the page could not be sent directly. It was saved as ' + file.download + ': upload that file on the Import page.');
  });
  const form = document.createElement('form');
  form.method = 'post';
  form.action = {{ target|tojson }};
  form.acceptCharset = 'utf-8';
  form.hidden = true;
  const values = { key: {{ key|tojson }}, api, notes: JSON.stringify(notes), venue: JSON.stringify(venue) };
  for (const [name, value] of Object.entries(values)) {
    const field = document.createElement('textarea');
    field.name = name;
    field.value = value;
    form.append(field);
  }
  document.body.append(form);
  form.submit();
})();
