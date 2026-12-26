// The import pages. Everything here is a shortcut: without it the forms work with one more click.
// app.js sends every form only once and shows the data-busy text of its button meanwhile.
(() => {
  const MAX_UPLOAD = 32 * 1024 * 1024;

  // Drop a file anywhere on the page. Outside the zone the browser would open it and leave Paperdesk.
  const zone = document.querySelector('[data-drop]');
  if (zone) {
    const input = zone.querySelector('input[type="file"]');
    const problem = zone.querySelector('[data-drop-problem]');
    const text = zone.querySelector('[data-drop-text]');
    const button = zone.querySelector('[data-drop-button]');
    text.textContent = 'Drop the PDF or JSON file here, or choose it';
    button.classList.add('hidden');         // a chosen file is read at once; then the button comes back to say so
    const check = () => {
      const file = input.files[0];
      problem.textContent = !file ? '' : file.size > MAX_UPLOAD ? 'This file is larger than 32 MB.'
        : /\.(pdf|json)$/i.test(file.name) ? '' : 'This is not a PDF or JSON file. Print the page as a PDF, or save the JSON.';
      if (problem.textContent) input.value = '';
      if (!input.value) return;
      button.classList.remove('hidden');
      zone.requestSubmit(button);
    };
    input.addEventListener('change', check);
    const hasFile = (event) => event.dataTransfer?.types.includes('Files');
    window.addEventListener('dragover', (event) => {
      if (!hasFile(event)) return;
      event.preventDefault();
      zone.classList.add('over');
    });
    window.addEventListener('dragleave', (event) => { if (!event.relatedTarget) zone.classList.remove('over'); });
    window.addEventListener('drop', (event) => {
      if (!hasFile(event)) return;
      event.preventDefault();
      zone.classList.remove('over');
      zone.scrollIntoView({ block: 'nearest' });
      if (event.dataTransfer.files.length > 1) {
        problem.textContent = 'One file at a time, please.';
        return;
      }
      input.files = event.dataTransfer.files;
      check();
    });
  }

  // The bookmark only works from the bookmarks bar.
  document.querySelector('[data-drag]')?.addEventListener('click', (event) => {
    event.preventDefault();
    event.currentTarget.parentElement.classList.add('told');
    event.currentTarget.parentElement.querySelector('[data-drag-help]').textContent = 'Not here: drag it to your bookmarks bar and click it on the OpenReview page.';
  });

  // "Copy address": the server fills the field in too, when the form is sent.
  const address = document.querySelector('[data-address]');
  address?.addEventListener('submit', (event) => {
    const link = address.elements.link.value.trim();
    const id = (link.match(/[?&](?:id|forum)=([\w-]{5,64})(?:[&#]|$)/) || link.match(/^([\w-]{5,64})$/) || [])[1];
    const problem = address.querySelector('[data-address-problem]');
    const result = address.querySelector('[data-address-result]');
    const field = result.querySelector('input');
    event.preventDefault();
    problem.textContent = id ? '' : 'This is not the address of a paper\'s page. It looks like https://openreview.net/forum?id=…';
    result.hidden = !id;
    if (!id) return;
    field.value = `https://api2.openreview.net/notes?${new URLSearchParams({ forum: id, details: 'presentation', limit: 1000 })}`;
    field.select();
    // The clipboard only exists on localhost and https; there the selected text can still be copied by hand.
    navigator.clipboard?.writeText(field.value).then(() => {
      const button = address.querySelector('button');
      button.lastChild.textContent = 'Copied';
      setTimeout(() => { button.lastChild.textContent = 'Copy address'; }, 2500);
    }, () => {});
  });

  // Another paper in the preview: show what would change there. What was typed is sent along and kept.
  const target = document.querySelector('[data-refresh]');
  if (target) {
    const button = document.querySelector('[data-refresh-button]');
    button.classList.add('hidden');
    target.addEventListener('change', () => target.form.requestSubmit(button));
  }

  // The list of papers on OpenReview.
  const count = document.querySelector('[data-selected-count]');
  if (count) {
    const boxes = [...document.querySelectorAll('.pick input')];
    const show = () => {
      const chosen = boxes.filter((box) => box.checked).length;
      count.textContent = chosen ? `${chosen} selected` : 'Nothing selected';
    };
    boxes.forEach((box) => box.addEventListener('change', show));
    document.querySelectorAll('[data-select-all]').forEach((button) => {
      button.classList.remove('hidden');
      button.addEventListener('click', () => {
        const own = [...document.querySelectorAll(`#${button.dataset.selectAll} input`)];
        const all = own.every((box) => box.checked);
        own.forEach((box) => { box.checked = !all; });
        show();
      });
    });
    show();
  }
})();
