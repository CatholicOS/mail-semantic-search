<?php

$labels = [];
$labels['toggle_label'] = 'Semantic search (AI)';
$labels['toggle_hint']  = 'Search by meaning across email content and PDF attachments (or prefix any query with ~)';
$labels['placeholder']  = 'Semantic search (by meaning)...';

$messages = [];
$messages['api_unavailable']     = 'Semantic search service unavailable; falling back to standard search.';
$messages['mailbox_not_indexed'] = 'Semantic search is not enabled for this mailbox; using standard search.';
