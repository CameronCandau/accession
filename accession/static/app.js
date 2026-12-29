(() => {
  const search = document.querySelector("#library-search");
  if (!search) return;
  const cards = [...document.querySelectorAll("[data-search]")];
  const count = document.querySelector("#library-count");
  const empty = document.querySelector("#library-no-results");
  const filterCatalog = () => {
    const query = search.value.trim().toLocaleLowerCase();
    let visible = 0;
    cards.forEach(card => {
      card.hidden = !card.dataset.search.toLocaleLowerCase().includes(query);
      if (!card.hidden) visible += 1;
    });
    count.textContent = `${visible} of ${cards.length} items`;
    empty.hidden = visible !== 0;
  };
  search.addEventListener("input", filterCatalog);
  filterCatalog();
})();
