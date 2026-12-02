(() => {
  const form = document.getElementById('practice-form');
  if (!form) return;

  const title = document.getElementById('practice-title');
  const result = document.getElementById('practice-result');
  const preview = document.getElementById('practice-preview-title');
  const example = document.getElementById('practice-example');

  function showPreview(text, useExample) {
    preview.textContent = text;
    example.hidden = !useExample;
    form.hidden = true;
    result.hidden = false;
    preview.focus();
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    const text = title.value.trim();
    if (!text) {
      title.setCustomValidity('先写一件你刚做过的事。');
      title.reportValidity();
      return;
    }
    showPreview(text, false);
  });

  title.addEventListener('input', () => title.setCustomValidity(''));
  document.getElementById('practice-use-example').addEventListener('click', () => {
    showPreview('给绿萝浇水', true);
  });
  document.getElementById('practice-restart').addEventListener('click', () => {
    result.hidden = true;
    preview.textContent = '';
    form.reset();
    title.setCustomValidity('');
    form.hidden = false;
    title.focus();
  });
  form.hidden = false;
})();
