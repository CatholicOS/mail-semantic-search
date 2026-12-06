<?php

/**
 * Paging tests for semantic search results, run against Roundcube's own code.
 *
 * Usage: RC_DIR=/path/to/roundcubemail-1.6.x php tests/pagination_test.php
 *
 * The test loads Roundcube's storage library and its mail action code from RC_DIR, swaps the
 * IMAP connection for an in-memory fake, and starts tests/fake_api.php as the search service.
 * Each scenario replays the steps Roundcube takes for a search request and the list requests
 * that follow (see program/actions/mail/{search,index,list}.php). The fake IMAP server finds
 * nothing for the semantic query, as Dovecot would; any message on page 2 must therefore come
 * from the plugin.
 */

$rc_dir = rtrim((string) getenv('RC_DIR'), '/');
if ($rc_dir === '' || !is_file("$rc_dir/program/lib/Roundcube/bootstrap.php")) {
    fwrite(STDERR, "Set RC_DIR to a Roundcube 1.6 source tree.\n");
    exit(2);
}

define('INSTALL_PATH', "$rc_dir/");
define('RCUBE_INSTALL_PATH', INSTALL_PATH);
require "$rc_dir/program/lib/Roundcube/bootstrap.php";
require "$rc_dir/program/include/rcmail_action.php";
require "$rc_dir/program/actions/mail/index.php";
require dirname(__DIR__) . '/semantic_search.php';

error_reporting(E_ALL);
ini_set('display_errors', 'stderr');
ini_set('log_errors', '0');
set_error_handler(function ($no, $str, $file, $line) {
    if (!(error_reporting() & $no)) {
        return false;  // silenced with @
    }
    throw new ErrorException($str, 0, $no, $file, $line);
});

/** The application object the plugin and Roundcube's actions talk to. */
class rcmail extends rcube
{
    public $action = '';
    public $task   = 'mail';

    public static function get_instance($mode = 0, $env = '')
    {
        if (!self::$instance) {
            self::$instance = new rcmail($env);
        }

        return self::$instance;
    }

    public function get_user_name()
    {
        return 'user@example.com';
    }
}

/** Records what the plugin and the actions send to the browser. */
class fake_output
{
    public $messages = [];
    public $env      = [];

    public function show_message($message, $type = 'notice', $vars = null)
    {
        $this->messages[] = $message;
    }

    public function set_env($name, $value)
    {
        $this->env[$name] = $value;
    }

    public function command(...$args)
    {
    }

    public function get_charset()
    {
        return RCUBE_CHARSET;
    }
}

/**
 * An IMAP server holding INBOX messages with UIDs 1-200. SEARCH, SORT and THREAD match
 * nothing, as Dovecot finds nothing for a natural-language query such as "~work".
 */
class fake_imap extends rcube_imap_generic
{
    public $commands = [];

    public function connected()
    {
        return true;
    }

    public function select($mailbox, $qresync_data = null)
    {
        return true;
    }

    public function getCapability($name)
    {
        switch (strtoupper($name)) {
            case 'SORT':
                return true;
            case 'THREAD':
                return ['REFERENCES', 'REFS'];
            default:
                return false;
        }
    }

    public function search($mailbox, $criteria, $return_uid = false, $items = [])
    {
        $this->commands[] = "SEARCH $criteria";
        return new rcube_result_index($mailbox, '* SEARCH');
    }

    public function sort($mailbox, $field = 'ARRIVAL', $criteria = '', $return_uid = false, $encoding = 'US-ASCII')
    {
        $this->commands[] = "SORT $criteria";
        return new rcube_result_index($mailbox, '* SORT');
    }

    public function thread($mailbox, $algorithm = 'REFERENCES', $criteria = '', $return_uid = false, $encoding = 'US-ASCII')
    {
        $this->commands[] = "THREAD $criteria";
        return new rcube_result_thread($mailbox, '* THREAD');
    }

    public function fetchHeaders($mailbox, $message_set, $is_uid = false, $bodystr = false, $add_headers = [], $query_items = [])
    {
        $headers = [];
        foreach ((array) $message_set as $uid) {
            $uid = (int) $uid;
            if ($uid >= 1 && $uid <= 200) {
                $h          = new rcube_message_header();
                $h->id      = $uid;
                $h->uid     = $uid;
                $h->subject = "Message $uid";
                $h->date    = date('r', 1700000000 + $uid * 3600);
                $h->timestamp = 1700000000 + $uid * 3600;
                $headers[$uid] = $h;
            }
        }

        return $headers;
    }
}

// -- environment ----------------------------------------------------------------------------

$tmp = sys_get_temp_dir() . '/semantic_search_test_' . getmypid();
mkdir("$tmp/plugins", 0700, true);
symlink(dirname(__DIR__), "$tmp/plugins/semantic_search");
file_put_contents("$tmp/token", "test-token\n");

$port   = 18000 + getmypid() % 1000;
$server = proc_open(
    [PHP_BINARY, '-S', "127.0.0.1:$port", __DIR__ . '/fake_api.php'],
    [['pipe', 'r'], ['file', '/dev/null', 'w'], ['file', '/dev/null', 'w']],
    $pipes
);
register_shutdown_function(function () use ($server, $tmp) {
    proc_terminate($server);
    @unlink("$tmp/plugins/semantic_search");
    @unlink("$tmp/token");
    @rmdir("$tmp/plugins");
    @rmdir($tmp);
});
for ($i = 0; $i < 50 && !@fsockopen('127.0.0.1', $port); $i++) {
    usleep(100000);
}

$_SESSION = ['language' => 'en_US'];

$rcmail          = rcmail::get_instance();
$rcmail->output  = new fake_output();
$rcmail->plugins = rcube_plugin_api::get_instance();
$rcmail->plugins->dir = "$tmp/plugins/";

$plugin = new semantic_search($rcmail->plugins);
$plugin->init();
$rcmail->config->set('semantic_search_api_url', "http://127.0.0.1:$port/search");
$rcmail->config->set('semantic_search_token_file', "$tmp/token");

// -- request simulation (mirrors program/actions/mail) --------------------------------------

/** Start a new HTTP request: fresh storage and input, session kept. */
function begin_request($action, array $get)
{
    $rcmail = rcmail::get_instance();
    $rcmail->action  = $action;
    $_GET = $_REQUEST = $get;
    $rcmail->storage = new rcube_imap();
    $rcmail->storage->conn = new fake_imap();
    $rcmail->storage->set_pagesize(50);
    $rcmail->plugins->exec_hook('startup', ['task' => 'mail', 'action' => $action]);
}

/** program/actions/mail/index.php: environment and stored search set. */
function index_run()
{
    $rcmail = rcmail::get_instance();
    rcmail_action_mail_index::init_env();
    if (!empty($_REQUEST['_search']) && isset($_SESSION['search'])
        && ($_SESSION['search_request'] ?? null) == $_REQUEST['_search']
    ) {
        $rcmail->storage->set_search_set($_SESSION['search']);
    }
}

/** A search from the search box (program/actions/mail/search.php). Returns page 1. */
function search_request($query, $criteria, $sort_col = 'date', array $extra = [])
{
    $rcmail = rcmail::get_instance();
    begin_request('search', ['_q' => $query, '_mbox' => 'INBOX', '_scope' => 'base'] + $extra);
    $_SESSION['sort_col']   = $sort_col;
    $_SESSION['sort_order'] = 'DESC';
    index_run();

    $rcmail->storage->set_page(1);
    $rcmail->storage->set_search_set(null);
    $_SESSION['page'] = 1;

    $rcmail->storage->search([], $criteria, RCUBE_CHARSET, $sort_col);
    $_SESSION['search']         = $rcmail->storage->get_search_set();
    $_SESSION['search_request'] = md5('INBOX' . 'base' . $query);

    return $rcmail->storage->list_messages('INBOX', 1, $sort_col, 'DESC');
}

/** A list request for one page of the stored search (program/actions/mail/list.php). */
function list_request($page, $sort_col = null)
{
    $rcmail = rcmail::get_instance();
    $get = ['_mbox' => 'INBOX', '_page' => $page, '_search' => $_SESSION['search_request']];
    begin_request('list', $get);
    if ($sort_col) {
        $_SESSION['sort_col'] = $sort_col;
    }
    index_run();

    $threading = (bool) $rcmail->storage->get_threading();
    $count     = $rcmail->storage->count('INBOX', $threading ? 'THREADS' : 'ALL');
    $headers   = $count
        ? $rcmail->storage->list_messages('INBOX', null, $_SESSION['sort_col'], $_SESSION['sort_order'])
        : [];
    $_SESSION['search'] = $rcmail->storage->get_search_set();

    return [$count, array_map(function ($h) { return $h->uid; }, $headers)];
}

/** An action that refreshes the stored search, such as delete.php or check_recent.php. */
function refresh_request($action)
{
    $rcmail = rcmail::get_instance();
    begin_request($action, ['_mbox' => 'INBOX', '_search' => $_SESSION['search_request']]);
    index_run();
    $_SESSION['search'] = $rcmail->storage->refresh_search();
}

function set_threading_pref($on)
{
    rcmail::get_instance()->config->set('message_threading', ['INBOX' => $on]);
}

// -- scenarios ------------------------------------------------------------------------------

$failures = 0;
function check($name, $ok, $detail = '')
{
    global $failures;
    echo ($ok ? 'ok   ' : 'FAIL ') . $name . ($ok || $detail === '' ? '' : " ($detail)") . "\n";
    $failures += $ok ? 0 : 1;
}

$criteria = 'OR HEADER SUBJECT "~work" BODY "~work"';
$hits     = range(101, 160);

// 1. Threads view on: page 2 lists the last 10 hits.
set_threading_pref(true);
begin_request('list', ['_mbox' => 'INBOX']);
index_run();
check('threads on: the folder is listed as threads', (bool) $rcmail->storage->get_threading());
$page1 = array_map(function ($h) { return $h->uid; }, search_request('~work', $criteria));
check('threads on: page 1 has 50 hits', count($page1) == 50 && !array_diff($page1, $hits));
[$count, $page2] = list_request(2);
check('threads on: count stays 60', $count == 60, "count $count");
check('threads on: page 2 has the other 10 hits',
    count($page2) == 10 && !array_diff($page2, $hits) && !array_intersect($page1, $page2),
    'page 2: ' . json_encode($page2));
[$count, $back] = list_request(1);
check('threads on: page 1 again is unchanged', $back == $page1);

// 2. List view, sort column changed on page 2: Roundcube re-runs the search.
set_threading_pref(false);
$page1 = array_map(function ($h) { return $h->uid; }, search_request('~work', $criteria));
[$count, $page2] = list_request(2, 'subject');
check('sort change: page 2 has 10 hits', count($page2) == 10 && !array_diff($page2, $hits),
    'page 2: ' . json_encode($page2));

// 3. A refresh after deleting or on new mail keeps the result.
search_request('~work', $criteria);
refresh_request('check-recent');
[$count, $page2] = list_request(2);
check('refresh: result kept', $count == 60 && count($page2) == 10, "count $count");

// 4. With the toggle on, the criteria carry no "~". The same criteria in a later ordinary
//    search must go to the IMAP server.
$plain = 'OR HEADER SUBJECT work BODY work';
search_request('work', $plain, 'date', ['_semantic' => '1']);
check('toggle: semantic result', $_SESSION['search'][1]->count() == 60);
search_request('work', $plain);
check('new plain search: not answered from the stored hits', empty($_SESSION['semantic_search'])
    && $_SESSION['search'][1]->count() == 0);

// 5. Other searches are not replayed.
search_request('~work', $criteria);
begin_request('list', ['_mbox' => 'INBOX']);
$result = $rcmail->storage->search('INBOX', 'UNSEEN', RCUBE_CHARSET, 'date');
check('different criteria: not replayed', $result->count() == 0);

echo $failures ? "$failures failed\n" : "all passed\n";
exit($failures ? 1 : 0);
