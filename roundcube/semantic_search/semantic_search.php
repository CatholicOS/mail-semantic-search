<?php

/**
 * Semantic Search plugin for Roundcube.
 *
 * Queries the local zero-plaintext pgvector search service (127.0.0.1:8095)
 * and returns matching (folder, UID) pairs to Roundcube via imap_search_before,
 * so Roundcube renders results natively from Dovecot without storing email text
 * in PostgreSQL.
 */
class semantic_search extends rcube_plugin
{
    public $task = 'mail';

    public function init()
    {
        $this->load_config();
        $this->add_texts('localization/', true);

        $rcmail = rcmail::get_instance();
        if ($rcmail->action === '' || $rcmail->action === 'index') {
            $this->include_script('semantic_search.js');
            $this->include_stylesheet('semantic_search.css');
            $rcmail->output->set_env('semantic_search_enabled', true);
        }

        $this->add_hook('startup', [$this, 'on_startup']);
        $this->add_hook('imap_search_before', [$this, 'on_imap_search_before']);
    }

    /**
     * Keep threading off while semantic results are listed.
     *
     * Roundcube sets threading from the user's preferences on every request, after the search
     * request that turned it off. With threading on, listing a stored search re-runs it to get
     * threads, which a semantic result cannot provide.
     */
    public function on_startup($args)
    {
        if ($this->active_search() === null) {
            return $args;
        }

        $rcmail = rcmail::get_instance();
        $mbox = (string) rcube_utils::get_input_string('_mbox', rcube_utils::INPUT_GPC, true);
        if ($mbox === '') {
            $mbox = isset($_SESSION['mbox']) && strlen($_SESSION['mbox']) ? $_SESSION['mbox'] : 'INBOX';
        }

        $threading = (array) $rcmail->config->get('message_threading', []);
        $threading[$mbox] = false;
        $rcmail->config->set('message_threading', $threading);

        // A switch to thread mode cannot apply to semantic results; ignore it until the search
        // is reset, rather than saving it and listing nothing.
        unset($_GET['_threads'], $_REQUEST['_threads']);

        return $args;
    }

    public function on_imap_search_before($args)
    {
        $rcmail = rcmail::get_instance();

        if ($rcmail->action === 'search') {
            // A new search replaces the stored semantic search, semantic or not.
            unset($_SESSION['semantic_search']);
        }
        else {
            // Roundcube runs a stored search again, without the search request's _q, when it
            // pages with threading on, changes the sort column, or refreshes the result after a
            // delete, move, flag change or new mail. Answer with the stored hits; otherwise
            // the IMAP server would search for the literal query and find nothing.
            $state = $_SESSION['semantic_search'] ?? null;
            if (is_array($state) && $args['search'] === $state['search']) {
                return $this->with_result($args, $state['hits'], $state['folders'], $state['multi']);
            }
        }

        $raw_q = rcube_utils::get_input_string('_q', rcube_utils::INPUT_GET, true);
        $flag  = rcube_utils::get_input_string('_semantic', rcube_utils::INPUT_GET);

        $raw_q = trim((string) $raw_q);
        $via_prefix = ($raw_q !== '' && str_starts_with($raw_q, '~'));

        if ($flag !== '1' && !$via_prefix) {
            return $args;
        }

        $query = $via_prefix ? trim(substr($raw_q, 1)) : $raw_q;
        if ($query === '') {
            return $args;
        }

        $mailbox = $rcmail->get_user_name();
        if (!$mailbox) {
            return $args;
        }

        $folders = null;
        if (is_array($args['folder']) && !empty($args['folder'])) {
            $folders = array_values($args['folder']);
        } elseif (is_string($args['folder']) && $args['folder'] !== '') {
            $folders = [$args['folder']];
        }

        // Translate Roundcube's date interval selector into ISO timestamps
        $interval = rcube_utils::get_input_string('_interval', rcube_utils::INPUT_GET);
        [$since, $before] = $this->parse_interval($interval);

        $payload = [
            'mailbox'   => $mailbox,
            'query'     => $query,
            'folders'   => $folders,
            'since'     => $since,
            'before'    => $before,
            'limit'     => (int) $rcmail->config->get('semantic_search_limit', 60),
            'min_score' => (float) $rcmail->config->get('semantic_search_min_score', 0.30),
        ];

        $resp = $this->call_api($payload);
        if ($resp === null) {
            $rcmail->output->show_message('semantic_search.api_unavailable', 'warning');
            return $args;
        }

        if (empty($resp['indexed'])) {
            $rcmail->output->show_message('semantic_search.mailbox_not_indexed', 'notice');
            return $args;
        }

        $hits = [];
        foreach ((array) ($resp['results'] ?? []) as $hit) {
            if (!is_array($hit)) {
                continue;
            }
            $f = (string) ($hit['folder'] ?? '');
            $u = (int) ($hit['uid'] ?? 0);
            if ($u > 0) {
                $hits[] = ['folder' => $f, 'uid' => $u];
            }
        }

        $is_multi = is_array($args['folder']) && count($args['folder']) > 1;

        // Remember the hits so that later re-runs of this search get the same answer
        $_SESSION['semantic_search'] = [
            'search'  => $args['search'],
            'folders' => $folders,
            'multi'   => $is_multi,
            'hits'    => $hits,
        ];

        return $this->with_result($args, $hits, $folders, $is_multi);
    }

    /**
     * The stored semantic search, if this request lists it again.
     *
     * @return array|null
     */
    private function active_search()
    {
        $state   = $_SESSION['semantic_search'] ?? null;
        $request = $_REQUEST['_search'] ?? null;

        if (!is_array($state) || !is_string($request) || $request === ''
            || ($_SESSION['search_request'] ?? null) !== $request
            || !isset($_SESSION['search'][0]) || $_SESSION['search'][0] !== $state['search']
        ) {
            return null;
        }

        return $state;
    }

    /**
     * Put semantic hits into the hook result.
     *
     * @param array      $args     imap_search_before hook arguments
     * @param array      $hits     Hits as ['folder' => string, 'uid' => int], best first
     * @param array|null $folders  Folders searched, null for the current folder
     * @param bool       $is_multi Whether more than one folder was searched
     *
     * @return array The hook arguments with the result set
     */
    private function with_result($args, $hits, $folders, $is_multi)
    {
        $rcmail = rcmail::get_instance();

        // Disable threading for semantic search results (matches Roundcube's multifolder behavior)
        $rcmail->storage->set_threading(false);

        $sort_order = strtoupper((string) $rcmail->config->get('message_sort_order', 'DESC'));
        if ($sort_order !== 'ASC' && $sort_order !== 'DESC') {
            $sort_order = 'DESC';
        }

        if ($is_multi) {
            $by_folder = [];
            foreach ($hits as $hit) {
                $f = (string) ($hit['folder'] ?? '');
                $u = (int) ($hit['uid'] ?? 0);
                if ($f !== '' && $u > 0) {
                    $by_folder[$f][] = $u;
                }
            }

            $mf = new rcube_result_multifolder($folders ?: array_keys($by_folder));
            foreach ($by_folder as $f => $uids) {
                $mf->add(new rcube_result_index($f, '* SORT ' . implode(' ', $uids), $sort_order));
            }
            $args['result'] = $mf;
        } else {
            $target_folder = $folders[0] ?? 'INBOX';
            $uids = [];
            foreach ($hits as $hit) {
                $u = (int) ($hit['uid'] ?? 0);
                if ($u > 0) {
                    $uids[] = $u;
                }
            }
            $data = empty($uids) ? '* SORT' : ('* SORT ' . implode(' ', $uids));
            $args['result'] = new rcube_result_index($target_folder, $data, $sort_order);
        }

        $args['search_sorted'] = true;
        return $args;
    }

    private function parse_interval($interval)
    {
        if (!$interval || !is_string($interval)) {
            return [null, null];
        }
        $now = new DateTimeImmutable('now', new DateTimeZone('UTC'));
        $map = [
            '1W'  => ['since',  '-1 week'],
            '1M'  => ['since',  '-1 month'],
            '1Y'  => ['since',  '-1 year'],
            '-1W' => ['before', '-1 week'],
            '-1M' => ['before', '-1 month'],
            '-1Y' => ['before', '-1 year'],
        ];
        if (!isset($map[$interval])) {
            return [null, null];
        }
        [$kind, $mod] = $map[$interval];
        $iso = $now->modify($mod)->format(DateTimeInterface::ATOM);
        return $kind === 'since' ? [$iso, null] : [null, $iso];
    }

    private function call_api(array $payload)
    {
        $rcmail     = rcmail::get_instance();
        $url        = $rcmail->config->get('semantic_search_api_url', 'http://127.0.0.1:8095/search');
        $token_file = $rcmail->config->get('semantic_search_token_file', '/etc/mail-semantic-search/api.token');
        $timeout    = (int) $rcmail->config->get('semantic_search_timeout', 8);

        $token = is_readable($token_file) ? trim((string) @file_get_contents($token_file)) : '';
        if ($token === '') {
            rcube::write_log('errors', 'semantic_search: cannot read API token from ' . $token_file);
            return null;
        }

        $ch = curl_init($url);
        if (!$ch) {
            return null;
        }

        curl_setopt_array($ch, [
            CURLOPT_POST           => true,
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_TIMEOUT        => $timeout,
            CURLOPT_CONNECTTIMEOUT => 3,
            CURLOPT_HTTPHEADER     => [
                'Content-Type: application/json',
                'Authorization: Bearer ' . $token,
            ],
            CURLOPT_POSTFIELDS     => json_encode($payload),
        ]);

        $raw  = curl_exec($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
        $err  = curl_error($ch);
        curl_close($ch);

        if ($raw === false || $code !== 200) {
            rcube::write_log('errors', sprintf('semantic_search: API HTTP %d (%s)', $code, $err));
            return null;
        }

        $decoded = json_decode($raw, true);
        return is_array($decoded) ? $decoded : null;
    }
}
