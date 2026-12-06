(function () {
  if (!window.rcmail) return;

  var STORAGE_KEY = 'rc_semantic_search_on';

  function isSemanticOn() {
    try {
      return sessionStorage.getItem(STORAGE_KEY) === '1';
    } catch (e) {
      return false;
    }
  }

  function setSemanticOn(val) {
    try {
      sessionStorage.setItem(STORAGE_KEY, val ? '1' : '0');
    } catch (e) {}
    syncUiState(val);
  }

  function syncUiState(on) {
    var input = $('#mailsearchform');
    var bar = input.closest('.searchbar');
    if (on) {
      bar.addClass('semantic-search-active');
      if (!input.data('orig-placeholder')) {
        input.data('orig-placeholder', input.attr('placeholder') || '');
      }
      input.attr('placeholder', rcmail.gettext('placeholder', 'semantic_search'));
    } else {
      bar.removeClass('semantic-search-active');
      if (input.data('orig-placeholder') !== undefined) {
        input.attr('placeholder', input.data('orig-placeholder'));
      }
    }
    $('#s_semantic').prop('checked', !!on);
  }

  function injectToggle() {
    var menu = $('#searchmenu .formcontent');
    if (!menu.length || $('#s_semantic').length) return;

    var label = rcmail.gettext('toggle_label', 'semantic_search');
    var hint  = rcmail.gettext('toggle_hint', 'semantic_search');
    var row = $(
      '<div class="semantic-search-row">' +
        '<div class="custom-control custom-switch">' +
          '<input type="checkbox" class="form-check-input custom-control-input" id="s_semantic" />' +
          '<label class="custom-control-label" for="s_semantic" title="' + $('<div>').text(hint).html() + '">' +
            $('<div>').text(label).html() +
          '</label>' +
        '</div>' +
      '</div>'
    );

    menu.prepend(row);
    $('#s_semantic').on('change', function () {
      setSemanticOn(this.checked);
    });
    syncUiState(isSemanticOn());
  }

  rcmail.addEventListener('init', function () {
    if (!rcmail.env.semantic_search_enabled) return;

    injectToggle();

    // Wrap rcmail.search_params so _semantic=1 is appended when active
    if (typeof rcmail.search_params === 'function' && !rcmail._semantic_wrapped) {
      var origSearchParams = rcmail.search_params;
      rcmail.search_params = function (search, filter) {
        var url = origSearchParams.call(this, search, filter);
        if (isSemanticOn() && url._q) {
          url._semantic = '1';
        }
        return url;
      };
      rcmail._semantic_wrapped = true;
    }
  });
})();
