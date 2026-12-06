<?php

/**
 * Stand-in for the semantic search service, for tests/pagination_test.php.
 *
 * Run with the PHP built-in server. Every search returns 60 hits in INBOX (UIDs 101-160, in a
 * fixed shuffled order), more than one 50-message page.
 */

header('Content-Type: application/json');

$auth = $_SERVER['HTTP_AUTHORIZATION'] ?? '';
if ($auth !== 'Bearer test-token') {
    http_response_code(401);
    echo json_encode(['error' => 'unauthorized']);
    return;
}

$uids = range(101, 160);
mt_srand(7);
shuffle($uids);

$results = [];
foreach ($uids as $i => $uid) {
    $results[] = ['folder' => 'INBOX', 'uid' => $uid, 'score' => 0.99 - $i / 100];
}

echo json_encode(['indexed' => true, 'results' => $results]);
