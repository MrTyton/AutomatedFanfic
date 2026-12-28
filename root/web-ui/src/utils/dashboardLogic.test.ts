import test from 'node:test'
import assert from 'node:assert/strict'
import {
    parseAndValidateUrlLines,
    filterRemainingInputAfterSubmit,
    aggregateRecentErrors,
    computeDirtySections,
    getStatusColor,
    buildTimelineBuckets,
    filterDownloadsByPeriod,
    buildLogAttemptBlocks,
    scrubPiiFromLogText,
    buildGitHubIssueDraft,
    buildGitHubIssueUrl,
    diagnoseErrorSignature,
    computeIniLineDiff,
    extractIniSections,
    extractSystemVersionsFromLogs,
    ensureExternalUrl,
    normalizeStoryUrl,
    formatAttemptBlockAsText,
    buildCalibreBookUrl,
    parseLogTimestamp,
    formatBlockTimeRange,
    categorizeSystemLog,
    updateStartupTracker,
    sortLogsChronologically,
} from './dashboardLogic.ts'
import { STATUS_COLORS, getSiteBadgeInfo } from '../statusColors.ts'

test('parseAndValidateUrlLines parses full and scheme-less URLs and detects disabled or duplicate sites', () => {
    const input = [
        'https://archiveofourown.org/works/54918203',
        'royalroad.com/fiction/82194/chronicles-of-ember',
        'https://www.wattpad.com/story/99999',
        'not_a_url',
    ].join('\n')

    const previews = parseAndValidateUrlLines(
        input,
        ['wattpad'],
        new Set(['https://archiveofourown.org/works/54918203'])
    )

    assert.equal(previews.length, 4)
    assert.equal(previews[0].site, 'archiveofourown')
    assert.equal(previews[0].inferredTitle, 'Work #54918203')
    assert.equal(previews[0].isValid, true)
    assert.equal(previews[0].isDuplicateInFlight, true)

    assert.equal(previews[1].site, 'royalroad')
    assert.equal(previews[1].inferredTitle, 'Chronicles of ember')
    assert.equal(previews[1].isValid, true)
    assert.equal(previews[1].isDisabledSite, false)

    assert.equal(previews[2].site, 'wattpad')
    assert.equal(previews[2].isDisabledSite, true)

    assert.equal(previews[3].isValid, false)
})

test('filterRemainingInputAfterSubmit preserves rejected URLs instead of clearing all input', () => {
    const raw = [
        'https://archiveofourown.org/works/111',
        'invalid-url',
        'https://www.wattpad.com/story/222',
    ]
    const results = [
        { accepted: true, message: 'Accepted' },
        { accepted: false, message: 'Rejected invalid URL' },
        { accepted: false, message: 'Site disabled' },
    ]
    const remaining = filterRemainingInputAfterSubmit(raw, results)
    assert.equal(remaining, 'invalid-url\nhttps://www.wattpad.com/story/222')
})

test('aggregateRecentErrors deduplicates by URL while accumulating failure occurrences', () => {
    const now = Date.now()
    const waiting = [
        {
            url: 'https://www.fanfiction.net/s/13904512/1/',
            site: 'fanfiction',
            title: 'Echoes of Eternity',
            attempt_number: 2,
            error_message: 'HTTP 503 Cloudflare challenge',
            updated_at: new Date(now - 60_000).toISOString(),
        },
    ]
    const recent = [
        {
            url: 'https://www.fanfiction.net/s/13904512/1/',
            site: 'fanfiction',
            title: 'Echoes of Eternity',
            status: 'failed',
            error_message: 'HTTP 503 Cloudflare challenge',
            completed_at: new Date(now - 120_000).toISOString(),
        },
        {
            url: 'https://www.wattpad.com/story/28901234',
            site: 'wattpad',
            title: 'The Clockwork Sentinel',
            status: 'abandoned',
            error_message: 'HTTP 404 Not Found',
            completed_at: new Date(now - 300_000).toISOString(),
        },
    ]

    const errors = aggregateRecentErrors(waiting, recent, now)
    assert.equal(errors.length, 2)
    assert.equal(errors[0].url, 'https://www.fanfiction.net/s/13904512/1/')
    assert.equal(errors[0].occurrences, 3)
    assert.equal(errors[1].occurrences, 1)
})

test('buildLogAttemptBlocks de-interleaves concurrent site worker logs into self-contained attempt blocks', () => {
    const interleavedLogs = [
        { timestamp: '2026-10-27 17:15:12', level: 'info', message: '(archiveofourown) Processing https://archiveofourown.org/works/45892012', thread_site: 'archiveofourown' },
        { timestamp: '2026-10-27 17:15:13', level: 'info', message: '(fanfiction) Processing https://www.fanfiction.net/s/13904512/1/', thread_site: 'fanfiction' },
        { timestamp: '2026-10-27 17:15:15', level: 'debug', message: '(archiveofourown) FanFicFare CLI: fetching metadata & chapter list', thread_site: 'archiveofourown' },
        { timestamp: '2026-10-27 17:15:16', level: 'error', message: '(fanfiction) Failed https://www.fanfiction.net/s/13904512/1/: HTTP 503 Cloudflare challenge', thread_site: 'fanfiction' },
        { timestamp: '2026-10-27 17:15:17', level: 'warning', message: 'FFWaiter: Queued retry #2 for https://www.fanfiction.net/s/13904512/1/ (backoff: 2.0m)', thread_site: 'fanfiction' },
        { timestamp: '2026-10-27 17:15:20', level: 'info', message: "(archiveofourown) Apprise notification dispatched for 'The Stars Are Cold and Bright'", thread_site: 'archiveofourown' },
    ]

    const blocks = buildLogAttemptBlocks(
        interleavedLogs,
        [
            {
                url: 'https://www.fanfiction.net/s/13904512/1/',
                title: 'Echoes of Eternity: Chapter 42',
                site: 'fanfiction',
                status: 'failed',
                error_message: 'HTTP 503: Cloudflare anti-bot challenge\nTraceback: line 142',
            },
        ],
        [],
        [{ url: 'https://www.fanfiction.net/s/13904512/1/', stage: 'waiting_retry' }]
    )

    assert.equal(blocks.length, 2)
    assert.equal(blocks[0].site, 'fanfiction')
    assert.equal(blocks[0].isActive, true)
    assert.equal(blocks[0].activeStage, 'waiting_retry')
    assert.equal(blocks[1].site, 'archiveofourown')
    assert.equal(blocks[1].isActive, false)

    const ao3Block = blocks.find((b) => b.site === 'archiveofourown')!
    const ffnBlock = blocks.find((b) => b.site === 'fanfiction')!

    assert.ok(ao3Block)
    assert.equal(ao3Block.status, 'success')
    assert.equal(ao3Block.lines.length, 3)
    assert.equal(ao3Block.title, 'The Stars Are Cold and Bright')

    assert.ok(ffnBlock)
    assert.equal(ffnBlock.status, 'failed')
    assert.equal(ffnBlock.lines.length, 3)
    assert.equal(ffnBlock.title, 'Echoes of Eternity: Chapter 42')
    assert.ok(ffnBlock.traceback?.includes('Traceback: line 142'))
})

test('buildLogAttemptBlocks groups startup messages with non-story URLs into single lifecycle block', () => {
    const startupLogs = [
        { timestamp: '2026-10-28 11:07:11', level: 'info', message: 'Starting AutomatedFanfic v6.15.0' },
        { timestamp: '2026-10-28 11:07:12', level: 'info', message: 'For issues and updates, please go to https://github.com/MrTyton/AutomatedFanfic' },
        { timestamp: '2026-10-28 11:07:12', level: 'info', message: 'Using configuration file: /config/config.toml' },
        { timestamp: '2026-10-28 11:07:12', level: 'info', message: 'Python version: 3.15.2 (CPython)' },
        { timestamp: '2026-10-28 11:07:12', level: 'info', message: 'OS / Platform: Linux-6.1.106-Unraid-x86_64-with-glibc2.41 [Docker container]' },
        { timestamp: '2026-10-28 11:07:13', level: 'info', message: 'Calibre version: 9.17.0' },
        { timestamp: '2026-10-28 11:07:13', level: 'info', message: 'FanFicFare version: 4.62.18' },
        { timestamp: '2026-10-28 11:07:13', level: 'info', message: 'Apprise version: 2.0.1' },
        { timestamp: '2026-10-28 11:07:13', level: 'info', message: '--- Configuration Details ---' },
        { timestamp: '2026-10-28 11:07:13', level: 'info', message: 'Email Server: imap.gmail.com' },
        { timestamp: '2026-10-28 11:07:13', level: 'info', message: 'Calibre Path: http://192.168.1.161:8195/#Fanfiction' },
        { timestamp: '2026-10-28 11:07:13', level: 'info', message: 'Generating URL parsers from FanFicFare adapters...' },
        { timestamp: '2026-10-28 11:07:13', level: 'info', message: 'Generated 111 URL parsers for site recognition' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'Spawning 1 Worker Pool Process with 15 threads to match max_workers=20' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'Configuration loaded successfully from /config/config.toml' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'Apprise enabled with 1 notification target(s).' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'WebServer: Starting on 0.0.0.0:8080' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'Web dashboard enabled on 0.0.0.0:8080' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'HistoryWriter: started' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'Starting all processes...' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'Supervisor: Starting helper services...' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'Worker worker_0 started' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'All processes started successfully' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'Processes running. Press Ctrl+C to stop gracefully.' },
        { timestamp: '2026-10-28 11:07:14', level: 'info', message: 'WebServer: History database connection established' },
    ]

    const blocks = buildLogAttemptBlocks(startupLogs)
    const storyBlocks = blocks.filter((b) => b.kind === 'story_attempt')
    assert.equal(storyBlocks.length, 0)

    const systemBlocks = blocks.filter((b) => b.kind === 'system')
    assert.equal(systemBlocks.length, 1)
    assert.equal(systemBlocks[0].title, 'Application Startup & Lifecycle')
    assert.equal(systemBlocks[0].lines.length, 25)
    assert.equal(systemBlocks[0].isActive, false)
})

test('ensureExternalUrl and normalizeStoryUrl convert scheme-less URLs into absolute HTTPS URLs', () => {
    assert.equal(
        ensureExternalUrl('forums.sufficientvelocity.com/threads/scientia-weaponizes-the-future.82203'),
        'https://forums.sufficientvelocity.com/threads/scientia-weaponizes-the-future.82203'
    )
    assert.equal(
        ensureExternalUrl('https://archiveofourown.org/works/123'),
        'https://archiveofourown.org/works/123'
    )
    assert.equal(
        ensureExternalUrl('http://192.168.1.161:8195/#Fanfiction'),
        'http://192.168.1.161:8195/#Fanfiction'
    )
    assert.equal(ensureExternalUrl(''), '#')
    assert.equal(ensureExternalUrl(undefined), '#')

    const storyAttemptLogs = [
        {
            timestamp: '2026-10-28 05:59:43',
            level: 'info',
            message: '(sufficientvelocity) Processing forums.sufficientvelocity.com/threads/scientia-weaponizes-the-future.82203',
            story_url: 'forums.sufficientvelocity.com/threads/scientia-weaponizes-the-future.82203',
            thread_site: 'sufficientvelocity',
        },
    ]

    const blocks = buildLogAttemptBlocks(storyAttemptLogs)
    assert.equal(blocks.length, 1)
    assert.equal(blocks[0].kind, 'story_attempt')
    assert.equal(
        blocks[0].url,
        'https://forums.sufficientvelocity.com/threads/scientia-weaponizes-the-future.82203'
    )
    assert.equal(
        ensureExternalUrl(blocks[0].url),
        'https://forums.sufficientvelocity.com/threads/scientia-weaponizes-the-future.82203'
    )
})

test('buildLogAttemptBlocks groups worker attempt lines with attempt_id and avoids temp dir titles', () => {
    const attemptId = 'worker_0-https://www.royalroad.com/fiction/12345-1719283921000'
    const workerLogs = [
        {
            timestamp: '2026-10-28 12:00:00',
            level: 'info',
            message: '(royalroad) Processing https://www.royalroad.com/fiction/12345',
            thread_site: 'royalroad',
            story_url: 'https://www.royalroad.com/fiction/12345',
            worker_id: 'worker_0',
            attempt_id: attemptId,
        },
        {
            timestamp: '2026-10-28 12:00:01',
            level: 'info',
            message: "(royalroad) Using temp directory: '/tmp/tmpcan0oqrg'",
            thread_site: 'royalroad',
            story_url: 'https://www.royalroad.com/fiction/12345',
            worker_id: 'worker_0',
            attempt_id: attemptId,
        },
        {
            timestamp: '2026-10-28 12:00:02',
            level: 'debug',
            message: "Executing FanFicFare directly: /tmp/tmpcan0oqrg/The Bee Dungeon.epub",
            worker_id: 'worker_0',
            story_url: 'https://www.royalroad.com/fiction/12345',
            attempt_id: attemptId,
        },
        {
            timestamp: '2026-10-28 12:00:05',
            level: 'info',
            message: "(royalroad) Successfully processed The Bee Dungeon",
            thread_site: 'royalroad',
            story_url: 'https://www.royalroad.com/fiction/12345',
            story_title: 'The Bee Dungeon',
            worker_id: 'worker_0',
            attempt_id: attemptId,
        },
        {
            timestamp: '2026-10-28 12:00:06',
            level: 'info',
            message: "Apprise notification for 'New Fanfiction Download': 'The Bee Dungeon' sent successfully to 1 target",
            thread_site: 'royalroad',
            story_url: 'https://www.royalroad.com/fiction/12345',
            story_title: 'The Bee Dungeon',
            worker_id: 'worker_0',
            attempt_id: attemptId,
        },
    ]

    const blocks = buildLogAttemptBlocks(workerLogs)
    assert.equal(blocks.length, 1)

    const block = blocks[0]
    assert.equal(block.kind, 'story_attempt')
    assert.equal(block.title, 'The Bee Dungeon')
    assert.notEqual(block.title, '/tmp/tmpcan0oqrg')
    assert.equal(block.lines.length, 5)
    assert.equal(block.status, 'success')
    assert.equal(block.isActive, false)
})

test('buildLogAttemptBlocks handles newest-first logs with identical timestamps without splitting startup block', () => {
    // Reverse chronological logs (newest first, identical second), with sequence numbers
    const newestFirstLogs = [
        { seq: 6, timestamp: '2026-10-28 06:45:29 PM', level: 'info', message: 'WebServer: Starting on 0.0.0.0:8080' },
        { seq: 5, timestamp: '2026-10-28 06:45:29 PM', level: 'info', message: 'All processes started successfully' },
        { seq: 4, timestamp: '2026-10-28 06:45:29 PM', level: 'info', message: 'Worker worker_0 started' },
        { seq: 3, timestamp: '2026-10-28 06:45:29 PM', level: 'info', message: '------------------------------' },
        { seq: 2, timestamp: '2026-10-28 06:45:29 PM', level: 'info', message: '--- Configuration Details ---' },
        { seq: 1, timestamp: '2026-10-28 06:45:29 PM', level: 'info', message: 'Starting AutomatedFanfic v6.15.1' },
    ]

    const blocks = buildLogAttemptBlocks(newestFirstLogs)
    assert.equal(blocks.length, 1)
    assert.equal(blocks[0].kind, 'system')
    assert.equal(blocks[0].title, 'Application Startup & Lifecycle')
    assert.equal(blocks[0].lines.length, 6)
    // Order inside the block must be chronological (seq 1 first, seq 6 last)
    assert.equal(blocks[0].lines[0].message, 'Starting AutomatedFanfic v6.15.1')
    assert.equal(blocks[0].lines[5].message, 'WebServer: Starting on 0.0.0.0:8080')
})

test('computeDirtySections tracks unsaved changes across all config sections and personal.ini', () => {
    const initCfg = {
        email: { mailbox: 'INBOX', sleep_time: 60 },
        calibre: { update_only: false },
    }
    const curCfg = {
        email: { mailbox: 'Alerts', sleep_time: 60 },
        calibre: { update_only: false },
    }
    const dirty = computeDirtySections(curCfg, initCfg, '[defaults]\nis_adult:true', '[defaults]\nis_adult:false')
    assert.deepEqual(dirty.email, ['mailbox'])
    assert.equal(dirty.calibre, undefined)
    assert.deepEqual(dirty['personal.ini'], ['content'])
})

test('computeDirtySections compares nested library_poller.sites deeply and ignores key order', () => {
    const initCfg = {
        library_poller: {
            enabled: true,
            sites: {
                fanfiction: { enabled: true, max_checks_per_day: 24, include_tags: [] },
            },
        },
    }
    const reorderedSame = {
        library_poller: {
            enabled: true,
            sites: {
                fanfiction: { include_tags: [], max_checks_per_day: 24, enabled: true },
            },
        },
    }
    assert.equal(computeDirtySections(reorderedSame, initCfg, '', '').library_poller, undefined)

    const modifiedNested = {
        library_poller: {
            enabled: true,
            sites: {
                fanfiction: { enabled: true, max_checks_per_day: 36, include_tags: [] },
            },
        },
    }
    assert.deepEqual(computeDirtySections(modifiedNested, initCfg, '', '').library_poller, ['sites'])

    const addedSite = {
        library_poller: {
            enabled: true,
            sites: {
                fanfiction: { enabled: true, max_checks_per_day: 24, include_tags: [] },
                royalroad: { enabled: true, max_checks_per_day: 24, include_tags: [] },
            },
        },
    }
    assert.deepEqual(computeDirtySections(addedSite, initCfg, '', '').library_poller, ['sites'])
})

test('getStatusColor maps semantic statuses to canonical hex colors', () => {
    assert.equal(getStatusColor('success'), STATUS_COLORS.success)
    assert.equal(getStatusColor('failed'), STATUS_COLORS.failed)
    assert.equal(getStatusColor('abandoned'), STATUS_COLORS.abandoned)
    assert.equal(getStatusColor('waiting'), STATUS_COLORS.waiting)
})

test('buildTimelineBuckets creates 24 hourly buckets for 24h and 7 daily buckets for 7d', () => {
    const now = Date.now()
    const sampleDownloads = [
        {
            url: 'https://archiveofourown.org/works/1',
            site: 'archiveofourown',
            title: 'One',
            calibre_id: '101',
            status: 'success',
            error_message: null,
            started_at: new Date(now - 30 * 60 * 1000).toISOString(),
            completed_at: new Date(now - 29 * 60 * 1000).toISOString(),
        },
    ]
    const b24 = buildTimelineBuckets(sampleDownloads, '24h', now)
    assert.equal(b24.length, 24)
    assert.equal(b24.reduce((acc, p) => acc + p.success, 0), 1)

    const b7 = buildTimelineBuckets(sampleDownloads, '7d', now)
    assert.equal(b7.length, 7)
    assert.equal(b7.reduce((acc, p) => acc + p.success, 0), 1)

    const filtered24 = filterDownloadsByPeriod(sampleDownloads, '24h', now)
    assert.equal(filtered24.length, 1)
})

test('scrubPiiFromLogText detects and redacts emails, tokens, cookies, paths, IPs, and optional story URLs', () => {
    const raw = [
        'UrlIngester: Authenticated as reader.jane@gmail.com from 192.168.1.44 (local 127.0.0.1)',
        'Cookiejar: cf_clearance=secret_cf_cookie_998877; session_id:abc123xyz',
        'Pushbullet token o.AbCdEfGhIjKlMnOpQrSt1234 loaded from /Users/jane/Library/Calibre',
        'Story https://archiveofourown.org/works/999999 titled Secret Starlight',
    ].join('\n')

    const res = scrubPiiFromLogText(raw, { redactStoryUrls: true, storyTitle: 'Secret Starlight' })
    assert.equal(res.redactionCount >= 7, true)
    assert.equal(res.text.includes('reader.jane@gmail.com'), false)
    assert.equal(res.text.includes('[REDACTED_EMAIL]'), true)
    assert.equal(res.text.includes('192.168.1.44'), false)
    assert.equal(res.text.includes('127.0.0.1'), true)
    assert.equal(res.text.includes('secret_cf_cookie_998877'), false)
    assert.equal(res.text.includes('cf_clearance=[REDACTED]'), true)
    assert.equal(res.text.includes('o.[REDACTED_TOKEN]'), true)
    assert.equal(res.text.includes('/Users/[REDACTED_USER]/Library/Calibre'), true)
    assert.equal(res.text.includes('[REDACTED_STORY_URL]'), true)
    assert.equal(res.text.includes('[REDACTED_STORY_TITLE]'), true)
})

test('buildGitHubIssueDraft includes startup logs and supports story redaction', () => {
    const draft = buildGitHubIssueDraft({
        block: {
            id: 'attempt-1',
            kind: 'story_attempt',
            site: 'fanfiction',
            url: 'https://www.fanfiction.net/s/13904512/1/',
            title: 'The Winds of Time',
            attemptNumber: 2,
            status: 'failed',
            isActive: true,
            activeStage: 'waiting_retry',
            startedAt: '2025-05-12 14:20:01',
            endedAt: '2025-05-12 14:20:10',
            lines: [
                {
                    timestamp: '2025-05-12 14:20:01',
                    level: 'ERROR',
                    message: '(fanfiction) Failed for user test.user@example.com with cf_clearance=my_secret_token',
                },
            ],
            traceback: 'Traceback (most recent call last):\n  File "/home/alice/fanfic/worker.py", line 42\nHTTPError: 403',
        },
        startupLogs: [
            { timestamp: '2025-05-12 14:00:01', level: 'info', message: 'Supervisor: Starting AutomatedFanfic process tree...' },
        ],
        scrubPii: true,
    })

    assert.equal(draft.title, '[Bug] (fanfiction) Download failure: The Winds of Time')
    assert.equal(draft.detectedPiiCount, 3)
    assert.equal(draft.body.includes('[REDACTED_EMAIL]'), true)
    assert.equal(draft.body.includes('cf_clearance=[REDACTED]'), true)
    assert.equal(draft.body.includes('/home/[REDACTED_USER]/fanfic/worker.py'), true)
    assert.equal(draft.body.includes('### Startup Log & Environment Context'), true)
    assert.equal(draft.body.includes('Supervisor: Starting AutomatedFanfic process tree...'), true)

    const { url, isTruncated } = buildGitHubIssueUrl({
        repo: 'MrTyton/AutomatedFanfic',
        title: draft.title,
        body: draft.body,
        labels: ['bug'],
    })
    assert.equal(isTruncated, false)
    assert.equal(url.startsWith('https://github.com/MrTyton/AutomatedFanfic/issues/new?'), true)
    assert.equal(url.includes('labels=bug'), true)
})

test('diagnoseErrorSignature identifies Cloudflare, 404, Auth, and Calibre errors', () => {
    const cf = diagnoseErrorSignature('HTTP 503: Cloudflare anti-bot challenge encountered')
    assert.equal(cf?.category, 'Anti-Bot / Cloudflare Challenge')
    assert.equal(cf?.configTab, 'personal.ini')

    const nf = diagnoseErrorSignature('Story has been removed or restricted by author (HTTP 404 Not Found)')
    assert.equal(nf?.category, 'Story Removed or Restricted (404)')

    const cal = diagnoseErrorSignature('Calibre database is locked by another process')
    assert.equal(cal?.category, 'Calibre Library Target Error')
    assert.equal(cal?.configTab, 'calibre')

    const ch = diagnoseErrorSignature('Failed: Chapter count mismatch between existing (20) and online (18)')
    assert.equal(ch?.category, 'Chapter Count Mismatch')

    // Story already contains chapters (e.g. Save Scumming with Calibre ID 14043)
    const upToDate = diagnoseErrorSignature('Save Scumming - RavensDagger_14043.epub already contains 220 chapters.')
    assert.equal(upToDate?.category, 'Already Up to Date')
    assert.equal(upToDate?.summary, 'The story already contains all chapters available online.')

    // Must NOT false-positive on 404 just because a Calibre ID contains '404' (e.g. 14043)
    const not404 = diagnoseErrorSignature('Save Scumming - RavensDagger_14043.epub: Connection timed out')
    assert.equal(not404, null)

    // Must NOT false-positive on 503, 401, or 403 due to Calibre IDs like 15034, 14012, 14035
    assert.equal(diagnoseErrorSignature('Story_15034.epub: Connection error'), null)
    assert.equal(diagnoseErrorSignature('Story_14012.epub: Connection error'), null)
    assert.equal(diagnoseErrorSignature('Story_14035.epub: Connection error'), null)

    // Chapter differences & newer timestamp skipping
    const chDiff = diagnoseErrorSignature('contains 25 chapters, more than source: 20.')
    assert.equal(chDiff?.category, 'Chapter Count Mismatch')

    const newerFile = diagnoseErrorSignature('File(story.epub) Updated(2026-11-04) more recently than Story(2026-11-03) - Skipping')
    assert.equal(newerFile?.category, 'File Newer Than Source')
})

test('computeIniLineDiff and extractIniSections parse INI changes and headers', () => {
    const sections = extractIniSections('[defaults]\nis_adult:true\n[epub]\ninclude_images:true')
    assert.equal(sections.length, 2)
    assert.equal(sections[0].name, 'defaults')
    assert.equal(sections[1].name, 'epub')

    const diff = computeIniLineDiff('[defaults]\nis_adult:false', '[defaults]\nis_adult:true')
    assert.equal(diff.some((d) => d.type === 'remove' && d.text.includes('false')), true)
    assert.equal(diff.some((d) => d.type === 'add' && d.text.includes('true')), true)
})

test('extractSystemVersionsFromLogs and buildGitHubIssueDraft include environment & component versions', () => {
    const startupLogs = [
        { timestamp: '2026-10-28 10:00:00', level: 'info', message: 'Starting AutomatedFanfic v6.14.0' },
        { timestamp: '2026-10-28 10:00:01', level: 'info', message: 'Python version: 3.13.2 (CPython)' },
        { timestamp: '2026-10-28 10:00:01', level: 'info', message: 'OS / Platform: Linux-6.6.137-aarch64 [Docker container]' },
        { timestamp: '2026-10-28 10:00:02', level: 'info', message: 'Calibre version: 7.26.0' },
        { timestamp: '2026-10-28 10:00:02', level: 'info', message: 'FanFicFare version: 4.44.0' },
        { timestamp: '2026-10-28 10:00:03', level: 'info', message: 'Apprise version: 1.9.0' },
    ]

    const versions = extractSystemVersionsFromLogs(startupLogs)
    assert.equal(versions.automatedfanfic, '6.14.0')
    assert.equal(versions.python, '3.13.2 (CPython)')
    assert.equal(versions.platform, 'Linux-6.6.137-aarch64 [Docker container]')
    assert.equal(versions.calibre, '7.26.0')
    assert.equal(versions.fanficfare, '4.44.0')
    assert.equal(versions.apprise, '1.9.0')

    const draft = buildGitHubIssueDraft({
        startupLogs,
        block: {
            id: 'err-1',
            kind: 'story_attempt',
            site: 'royalroad',
            url: 'https://royalroad.com/fiction/12345',
            title: 'Test Story',
            attemptNumber: 1,
            status: 'failed',
            isActive: false,
            startedAt: '2026-10-28 10:05:00',
            endedAt: '2026-10-28 10:05:05',
            lines: [{ timestamp: '2026-10-28 10:05:02', level: 'error', message: 'Download failed' }],
            traceback: 'Traceback: something failed in worker',
        },
    })

    assert.ok(draft.body.includes('### Environment & Component Versions'))
    assert.ok(draft.body.includes('- **AutomatedFanfic**: `v6.14.0`'))
    assert.ok(draft.body.includes('- **Python**: `3.13.2 (CPython)`'))
    assert.ok(draft.body.includes('- **FanFicFare**: `4.44.0`'))
    assert.ok(draft.body.includes('- **Calibre**: `7.26.0`'))
    assert.ok(draft.body.includes('- **Apprise**: `1.9.0`'))
})

test('buildLogAttemptBlocks guarantees lines read top-to-bottom (chronological) for burst logs in identical second', () => {
    // API returns logs newest-first (as returned by GET /api/logs)
    const burstLogsNewestFirst = [
        {
            seq: 20,
            timestamp: '2026-10-28 07:32:03 PM',
            level: 'info',
            message: 'Executing FanFicFare directly: /tmp/tmpcherhunw/Summoned A Hundred Years Too L - Hippo__13959.epub',
            story_url: 'https://royalroad.com/fiction/164248',
            worker_id: 'worker_0',
        },
        {
            seq: 19,
            timestamp: '2026-10-28 07:32:03 PM',
            level: 'info',
            message: '(royalroad) Updating /tmp/tmpcherhunw/Summoned A Hundred Years Too L - Hippo__13959.epub',
            story_url: 'https://royalroad.com/fiction/164248',
            worker_id: 'worker_0',
        },
        {
            seq: 18,
            timestamp: '2026-10-28 07:32:03 PM',
            level: 'info',
            message: '(royalroad) Processing royalroad.com/fiction/164248',
            story_url: 'https://royalroad.com/fiction/164248',
            worker_id: 'worker_0',
        },
        {
            seq: 17,
            timestamp: '2026-10-28 07:32:03 PM',
            level: 'debug',
            message: '(royalroad) Using temp directory: /tmp/tmpcherhunw',
            story_url: 'https://royalroad.com/fiction/164248',
            worker_id: 'worker_0',
        },
        {
            seq: 16,
            timestamp: '2026-10-28 07:32:03 PM',
            level: 'debug',
            message: 'Single story URL detected: https://royalroad.com/fiction/164248',
            story_url: 'https://royalroad.com/fiction/164248',
        },
    ]

    const blocks = buildLogAttemptBlocks(burstLogsNewestFirst)
    assert.equal(blocks.length, 1)

    const block = blocks[0]
    assert.equal(block.kind, 'story_attempt')
    assert.equal(block.url, 'https://royalroad.com/fiction/164248')
    assert.equal(block.lines.length, 5)

    // Lines must be ordered top-to-bottom: earliest step first, latest step last
    assert.ok(block.lines[0].message.includes('Single story URL detected'))
    assert.ok(block.lines[1].message.includes('Using temp directory'))
    assert.ok(block.lines[2].message.includes('Processing royalroad.com/fiction/164248'))
    assert.ok(block.lines[3].message.includes('Updating /tmp/tmpcherhunw'))
    assert.ok(block.lines[4].message.includes('Executing FanFicFare directly'))

    // Formatted text must also read top-to-bottom
    const text = formatAttemptBlockAsText(block)
    const singleIdx = text.indexOf('Single story URL detected')
    const procIdx = text.indexOf('Processing royalroad.com/fiction/164248')
    const execIdx = text.indexOf('Executing FanFicFare directly')
    assert.ok(singleIdx !== -1 && procIdx !== -1 && execIdx !== -1)
    assert.ok(singleIdx < procIdx)
    assert.ok(procIdx < execIdx)
})

test('buildCalibreBookUrl generates correct Calibre Content Server book detail URLs', () => {
    // 1. User standard format: host + #LibraryName
    assert.equal(
        buildCalibreBookUrl('http://192.168.1.161:8195/#Fanfiction', 13996),
        'http://192.168.1.161:8195/#book_id=13996&library_id=Fanfiction&panel=book_details'
    )

    // 2. ID passed with '#' prefix
    assert.equal(
        buildCalibreBookUrl('http://192.168.1.161:8195/#Fanfiction', '#13996'),
        'http://192.168.1.161:8195/#book_id=13996&library_id=Fanfiction&panel=book_details'
    )

    // 3. Previously malformed URL with appended book_id fixed cleanly
    assert.equal(
        buildCalibreBookUrl('http://192.168.1.161:8195/#Fanfiction&book_id=13993', '13996'),
        'http://192.168.1.161:8195/#book_id=13996&library_id=Fanfiction&panel=book_details'
    )

    // 4. URL already having library_id in hash params
    assert.equal(
        buildCalibreBookUrl('http://192.168.1.161:8195/#library_id=Fanfiction&panel=book_list', 13996),
        'http://192.168.1.161:8195/#book_id=13996&library_id=Fanfiction&panel=book_details'
    )

    // 5. URL with subpath prefix
    assert.equal(
        buildCalibreBookUrl('http://192.168.1.161:8195/calibre/#Fanfiction', 13996),
        'http://192.168.1.161:8195/calibre/#book_id=13996&library_id=Fanfiction&panel=book_details'
    )

    // 6. Base server URL without library hash
    assert.equal(
        buildCalibreBookUrl('http://192.168.1.161:8195', 13996),
        'http://192.168.1.161:8195/#book_id=13996&panel=book_details'
    )
    assert.equal(
        buildCalibreBookUrl('http://192.168.1.161:8195/', 13996),
        'http://192.168.1.161:8195/#book_id=13996&panel=book_details'
    )

    // 7. Null/undefined/empty cases
    assert.equal(buildCalibreBookUrl(null, 13996), '')
    assert.equal(buildCalibreBookUrl(undefined, 13996), '')
    assert.equal(buildCalibreBookUrl('http://192.168.1.161:8195/#Fanfiction', null), '')
    assert.equal(buildCalibreBookUrl('http://192.168.1.161:8195/#Fanfiction', undefined), '')
    assert.equal(buildCalibreBookUrl('', 13996), '')
    assert.equal(buildCalibreBookUrl('http://192.168.1.161:8195/#Fanfiction', ''), '')
})

test('getSiteBadgeInfo algorithmically generates display name, key, and distinct colors without hardcoded limits', () => {
    const ao3 = getSiteBadgeInfo('archiveofourown.org')
    assert.equal(ao3.name, 'AO3')
    assert.equal(ao3.key, 'archiveofourown')
    assert.ok(ao3.color.startsWith('hsl('))

    const ffnet = getSiteBadgeInfo('fanfiction.net')
    assert.equal(ffnet.name, 'FF.net')
    assert.equal(ffnet.key, 'fanfiction')

    const qq = getSiteBadgeInfo('forum.questionablequesting.com')
    assert.equal(qq.name, 'Questionable Questing')
    assert.equal(qq.key, 'questionablequesting')
    assert.ok(qq.color.startsWith('hsl('))

    const sv = getSiteBadgeInfo('forums.sufficientvelocity.com')
    assert.equal(sv.name, 'Sufficient Velocity')
    assert.equal(sv.key, 'sufficientvelocity')

    const fp = getSiteBadgeInfo('fictionpress.com')
    assert.equal(fp.name, 'Fiction Press')
    assert.equal(fp.key, 'fictionpress')

    const custom = getSiteBadgeInfo('my-custom-archive.org')
    assert.equal(custom.name, 'My Custom Archive')
    assert.equal(custom.key, 'mycustomarchive')

    // Different sites get algorithmically distinct colors
    assert.notEqual(qq.color, sv.color)
    assert.notEqual(fp.color, custom.color)

    // Empty/falsy fallback
    const fallback = getSiteBadgeInfo('')
    assert.equal(fallback.name, 'Web')
    assert.equal(fallback.key, 'web')
})

test('parseLogTimestamp accurately parses 12-hour AM/PM, 24-hour, and ISO formats', () => {
    const tAm = parseLogTimestamp('2026-10-29 01:05:22 AM')
    const tPm = parseLogTimestamp('2026-10-29 01:05:22 PM')
    assert.equal(tPm - tAm, 12 * 3600 * 1000)

    const midnight = parseLogTimestamp('2026-10-29 12:00:00 AM')
    const noon = parseLogTimestamp('2026-10-29 12:00:00 PM')
    assert.equal(noon - midnight, 12 * 3600 * 1000)

    const iso = parseLogTimestamp('2026-10-29T12:00:00Z')
    assert.ok(iso > 0)
    assert.equal(parseLogTimestamp(''), 0)
    assert.equal(parseLogTimestamp(null), 0)
})

test('formatBlockTimeRange formats times with AM/PM and multi-day date prefixes without losing context', () => {
    // Same day range
    assert.equal(
        formatBlockTimeRange('2026-10-29 01:02:26 AM', '2026-10-29 01:03:35 AM'),
        '01:02:26 AM → 01:03:35 AM'
    )

    // Identical start and end
    assert.equal(
        formatBlockTimeRange('2026-10-29 01:02:26 AM', '2026-10-29 01:02:26 AM'),
        'Updated 01:02:26 AM'
    )

    // Multi-day range (spanning midnight / days)
    const multiDay = formatBlockTimeRange('2026-10-28 11:44:29 PM', '2026-10-29 07:51:24 AM')
    assert.ok(multiDay.includes('11:44:29 PM'))
    assert.ok(multiDay.includes('07:51:24 AM'))
    assert.ok(multiDay.includes('→'))
})

test('buildLogAttemptBlocks preserves past story attempts while omitting obsolete system logs from before current startup', () => {
    const mixedLogs = [
        // Story attempt from before the current startup (MUST be preserved)
        { seq: 90, timestamp: '2026-10-29 01:00:00 AM', level: 'info', story_url: 'https://archiveofourown.org/works/12345', message: 'Successfully processed https://archiveofourown.org/works/12345' },

        // Shutdown from previous run (must be omitted)
        { seq: 100, timestamp: '2026-10-29 01:01:22 AM', level: 'info', message: 'WebServer: History database connection closed' },
        { seq: 101, timestamp: '2026-10-29 01:01:25 AM', level: 'warning', message: 'Received signal SIGTERM, initiating graceful shutdown...' },

        // Startup of run 1 (obsolete run, must be omitted)
        { seq: 1, timestamp: '2026-10-29 01:02:26 AM', level: 'info', message: 'Starting AutomatedFanfic v6.15.6' },
        { seq: 2, timestamp: '2026-10-29 01:02:26 AM', level: 'info', message: 'Configuration loaded successfully from /config/config.toml' },
        { seq: 3, timestamp: '2026-10-29 01:02:26 AM', level: 'info', message: 'Generated 111 URL parsers for site recognition' },

        // Startup of run 2 (CURRENT active startup, must be kept)
        { seq: 10, timestamp: '2026-10-29 01:03:35 AM', level: 'info', message: 'Starting AutomatedFanfic v6.15.7' },
        { seq: 11, timestamp: '2026-10-29 01:03:36 AM', level: 'info', message: 'All processes started successfully' },

        // IMAP errors during current run (must be kept in isolated email watcher block)
        { seq: 50, timestamp: '2026-10-29 02:33:17 AM', level: 'error', message: 'EmailWatcher: IMAP IDLE error (EOF occurred in violation of protocol (_ssl.c:875)), falling back to immediate check' },
        { seq: 51, timestamp: '2026-10-29 02:58:42 AM', level: 'error', message: 'EmailWatcher: IMAP IDLE error (EOF occurred in violation of protocol (_ssl.c:875)), falling back to immediate check' },
    ]

    const blocks = buildLogAttemptBlocks(mixedLogs)

    // 1. Story attempt from before the reboot is preserved
    const storyBlock = blocks.find((b) => b.kind === 'story_attempt')
    assert.ok(storyBlock)
    assert.equal(storyBlock.url, 'https://archiveofourown.org/works/12345')

    // 2. Only the CURRENT startup block is present (obsolete startup from run 1 is omitted)
    const startupBlocks = blocks.filter((b) => b.title === 'Application Startup & Lifecycle')
    assert.equal(startupBlocks.length, 1)
    assert.equal(startupBlocks[0].status, 'system')
    assert.ok(startupBlocks[0].lines.some((l) => l.message.includes('v6.15.7')))
    assert.ok(!startupBlocks[0].lines.some((l) => l.message.includes('v6.15.6')))

    // 3. Old shutdown from before current startup is omitted
    const shutdownBlock = blocks.find((b) => b.title === 'System Shutdown & Teardown')
    assert.equal(shutdownBlock, undefined)

    // 4. Current run Email Watcher errors have their own failed blocks
    const emailBlocks = blocks.filter((b) => b.title === 'Email Watcher & IMAP')
    assert.equal(emailBlocks.length, 2)
    for (const eb of emailBlocks) {
        assert.equal(eb.status, 'failed')
        assert.ok(eb.lines.every((l) => l.message.includes('IMAP IDLE error')))
    }
})

test('buildLogAttemptBlocks does not create phantom attempt #2 when story URL appears in email/coordinator before worker starts', () => {
    const liveLogs = [
        {
            seq: 11909,
            timestamp: '2026-11-01 06:33:09 AM',
            level: 'info',
            message: 'Adding www.fanfiction.net/s/14284945/1/ to the ingestion queue (Site: fanfiction)',
        },
        {
            seq: 11910,
            timestamp: '2026-11-01 06:33:09 AM',
            level: 'debug',
            message: 'Single story URL detected: https://www.fanfiction.net/s/14284945/1/',
        },
        {
            seq: 11911,
            timestamp: '2026-11-01 06:33:09 AM',
            level: 'debug',
            message: 'Coordinator: Added www.fanfiction.net/s/14284945/1/ to backlog (Site: fanfiction)',
        },
        {
            seq: 11916,
            timestamp: '2026-11-01 06:33:09 AM',
            level: 'info',
            message: '(fanfiction) Processing www.fanfiction.net/s/14284945/1/',
            thread_site: 'fanfiction',
            story_url: 'www.fanfiction.net/s/14284945/1/',
            worker_id: 'worker_0',
            attempt_id: 'worker_0-www.fanfiction.net/s/14284945/1/-1793543589033',
        },
        {
            seq: 11917,
            timestamp: '2026-11-01 06:33:09 AM',
            level: 'debug',
            message: "\t(fanfiction) Extracted title from filename: Remnant's Blonde Bard - Coeur Al'Aran_13955",
            thread_site: 'fanfiction',
            story_url: 'www.fanfiction.net/s/14284945/1/',
            story_title: "Remnant's Blonde Bard - Coeur Al'Aran_13955",
            worker_id: 'worker_0',
            attempt_id: 'worker_0-www.fanfiction.net/s/14284945/1/-1793543589033',
        },
        {
            seq: 11947,
            timestamp: '2026-11-01 06:33:56 AM',
            level: 'info',
            message: "\t(fanfiction) Successfully processed Remnant's Blonde Bard",
            thread_site: 'fanfiction',
            story_url: 'www.fanfiction.net/s/14284945/1/',
            story_title: "Remnant's Blonde Bard",
            worker_id: 'worker_0',
            attempt_id: 'worker_0-www.fanfiction.net/s/14284945/1/-1793543589033',
        },
    ]

    const blocks = buildLogAttemptBlocks(liveLogs)
    const storyBlocks = blocks.filter((b) => b.kind === 'story_attempt')

    // Must be exactly 1 block, NOT 2 separate blocks!
    assert.equal(storyBlocks.length, 1)

    const block = storyBlocks[0]
    assert.equal(block.title, "Remnant's Blonde Bard")
    assert.equal(block.status, 'success')
    // Crucially: attemptNumber must be 1, NOT 2 (Retry #1)!
    assert.equal(block.attemptNumber, 1)
    // All pre-worker detection and worker execution lines must be included in this single block
    assert.ok(block.lines.some((l) => l.message.includes('Single story URL detected')))
    assert.ok(block.lines.some((l) => l.message.includes('Successfully processed')))
})

test('buildLogAttemptBlocks ties multiple attempts for the same story URL together with an attempts array', () => {
    const multiAttemptLogs = [
        // Attempt 1: fails
        {
            seq: 1,
            timestamp: '2026-11-01 07:00:00 AM',
            level: 'info',
            message: '(fanfiction) Processing https://www.fanfiction.net/s/99999/1/',
            thread_site: 'fanfiction',
            story_url: 'https://www.fanfiction.net/s/99999/1/',
            worker_id: 'worker_0',
            attempt_id: 'worker_0-attempt-1',
        },
        {
            seq: 2,
            timestamp: '2026-11-01 07:00:05 AM',
            level: 'error',
            message: '(fanfiction) Failed to download https://www.fanfiction.net/s/99999/1/: Connection reset by peer',
            thread_site: 'fanfiction',
            story_url: 'https://www.fanfiction.net/s/99999/1/',
            worker_id: 'worker_0',
            attempt_id: 'worker_0-attempt-1',
        },
        {
            seq: 3,
            timestamp: '2026-11-01 07:00:06 AM',
            level: 'info',
            message: 'Queued retry #1 for https://www.fanfiction.net/s/99999/1/ in 1 minute',
        },
        // Attempt 2 (Retry #1): succeeds
        {
            seq: 10,
            timestamp: '2026-11-01 07:01:06 AM',
            level: 'info',
            message: '(fanfiction) Processing https://www.fanfiction.net/s/99999/1/',
            thread_site: 'fanfiction',
            story_url: 'https://www.fanfiction.net/s/99999/1/',
            worker_id: 'worker_1',
            attempt_id: 'worker_1-attempt-2',
        },
        {
            seq: 11,
            timestamp: '2026-11-01 07:01:10 AM',
            level: 'info',
            message: '(fanfiction) Successfully processed Cool Story',
            thread_site: 'fanfiction',
            story_url: 'https://www.fanfiction.net/s/99999/1/',
            story_title: 'Cool Story',
            worker_id: 'worker_1',
            attempt_id: 'worker_1-attempt-2',
        },
    ]

    const blocks = buildLogAttemptBlocks(multiAttemptLogs)
    const storyBlocks = blocks.filter((b) => b.kind === 'story_attempt')

    // Multiple attempts for the same story URL must be combined into exactly 1 card
    assert.equal(storyBlocks.length, 1)
    const primary = storyBlocks[0]

    assert.equal(primary.attemptNumber, 2)
    assert.equal(primary.status, 'success')

    // All attempt blocks are linked together through their attempts property!
    assert.ok(primary.attempts)
    assert.equal(primary.attempts.length, 2)

    const [att1, att2] = primary.attempts
    assert.equal(att1.attemptNumber, 1)
    assert.equal(att1.status, 'failed')
    assert.equal(att2.attemptNumber, 2)
    assert.equal(att2.status, 'success')

    assert.equal(att1.id, 'worker_0-attempt-1')
    assert.equal(att2.id, 'worker_1-attempt-2')

    // Formatted text for Attempt 2 must include the summary/trace of Attempt 1
    const text = formatAttemptBlockAsText(att2)
    assert.ok(text.includes('Attempt #2'))
    assert.ok(text.includes('Attempt #1'))
    assert.ok(text.includes('Connection reset by peer'))
})
test('buildLogAttemptBlocks does not fragment startup into multiple accordion blocks when interleaved with supervisor or webserver events', () => {
    const burstStartupLogs = [
        { seq: 1, timestamp: '2026-11-01 10:57:41 PM', level: 'info', message: 'Configuration loaded successfully from /config/config.toml' },
        { seq: 2, timestamp: '2026-11-01 10:57:41 PM', level: 'info', message: 'Starting AutomatedFanfic v7.0.2' },
        { seq: 3, timestamp: '2026-11-01 10:57:41 PM', level: 'debug', message: 'ProcessManager initialized' },
        { seq: 4, timestamp: '2026-11-01 10:57:41 PM', level: 'debug', message: 'Signal handlers configured' },
        { seq: 5, timestamp: '2026-11-01 10:57:42 PM', level: 'info', message: 'Generating URL parsers from fanficfare adapters...' },
        { seq: 6, timestamp: '2026-11-01 10:57:42 PM', level: 'info', message: 'Generated 111 URL parsers for site recognition' },
        { seq: 7, timestamp: '2026-11-01 10:57:42 PM', level: 'info', message: 'Spawning 1 Worker Pool Process with 15 threads (reserved 5 slots for support processes) to match max_workers=20' },
        { seq: 8, timestamp: '2026-11-01 10:57:42 PM', level: 'debug', message: 'Pushbullet device specified: Foldly. Finding device ID...' },
        { seq: 9, timestamp: '2026-11-01 10:57:42 PM', level: 'info', message: 'Apprise enabled with 1 notification target(s).' },
        { seq: 10, timestamp: '2026-11-01 10:57:43 PM', level: 'info', message: 'HistoryWriter: started' },
        { seq: 11, timestamp: '2026-11-01 10:57:43 PM', level: 'debug', message: 'Registered process: supervisor' },
        { seq: 12, timestamp: '2026-11-01 10:57:43 PM', level: 'info', message: 'Web dashboard enabled on 0.0.0.0:8080' },
        { seq: 13, timestamp: '2026-11-01 10:57:43 PM', level: 'info', message: 'Starting all processes...' },
        { seq: 14, timestamp: '2026-11-01 10:57:43 PM', level: 'debug', message: 'Started process: supervisor (PID: 93)' },
        { seq: 15, timestamp: '2026-11-01 10:57:43 PM', level: 'info', message: 'All processes started successfully' },
        { seq: 16, timestamp: '2026-11-01 10:57:43 PM', level: 'info', message: 'Processes running. Press Ctrl+C to stop gracefully.' },
        { seq: 17, timestamp: '2026-11-01 10:57:43 PM', level: 'info', message: 'Worker worker_0 started' },
        { seq: 18, timestamp: '2026-11-01 10:57:43 PM', level: 'info', message: 'Supervisor: Starting helper services...' },
        { seq: 19, timestamp: '2026-11-01 10:57:43 PM', level: 'debug', message: 'Supervisor: Started Coordinator' },
        { seq: 20, timestamp: '2026-11-01 10:57:44 PM', level: 'info', message: 'WebServer: Starting on 0.0.0.0:8080' },
        { seq: 21, timestamp: '2026-11-01 10:57:44 PM', level: 'debug', message: 'WebServer: using config-file host=0.0.0.0 port=8080' },
        { seq: 22, timestamp: '2026-11-01 10:57:44 PM', level: 'info', message: 'Configuration loaded successfully from /config/config.toml' },
        { seq: 23, timestamp: '2026-11-01 10:57:44 PM', level: 'info', message: 'WebServer: History database connection established' },
        { seq: 24, timestamp: '2026-11-01 10:57:45 PM', level: 'debug', message: 'EmailWatcher: entered IMAP IDLE mode' },
    ]

    const blocks = buildLogAttemptBlocks(burstStartupLogs)
    const startupBlocks = blocks.filter((b) => b.title === 'Application Startup & Lifecycle')
    assert.equal(startupBlocks.length, 1)
    assert.equal(startupBlocks[0].lines.length, 24)
    assert.equal(startupBlocks[0].lines[0].message, 'Configuration loaded successfully from /config/config.toml')
    assert.equal(startupBlocks[0].lines[23].message, 'EmailWatcher: entered IMAP IDLE mode')
})
test('updateStartupTracker enforces AND condition across all expected subsystems', () => {
    const tracker = {
        coreReady: false,
        webExpected: false,
        webReady: false,
        emailExpected: false,
        emailReady: false,
        emailDisabled: false,
    }

    // 1. Initial config dump logs expectations
    assert.equal(updateStartupTracker(tracker, 'Web dashboard enabled on 0.0.0.0:8080'), false)
    assert.equal(tracker.webExpected, true)

    assert.equal(updateStartupTracker(tracker, 'Email account: user@example.com'), false)
    assert.equal(tracker.emailExpected, true)

    // 2. Core processes start up - should NOT complete because Web and Email are not ready yet
    assert.equal(updateStartupTracker(tracker, 'Processes running. Press Ctrl+C to stop gracefully.'), false)
    assert.equal(tracker.coreReady, true)

    // 3. WebServer finishes - still NOT complete because Email is not ready yet
    assert.equal(updateStartupTracker(tracker, 'WebServer: History database connection established'), false)
    assert.equal(tracker.webReady, true)

    // 4. EmailWatcher finishes - now ALL expected systems are ready (AND satisfied!)
    assert.equal(updateStartupTracker(tracker, 'EmailWatcher: entered IMAP IDLE mode'), true)
    assert.equal(tracker.emailReady, true)
})

test('updateStartupTracker treats disabled email ingest as not expected', () => {
    const tracker = {
        coreReady: false,
        webExpected: false,
        webReady: false,
        emailExpected: false,
        emailReady: false,
        emailDisabled: false,
    }

    // 1. Startup logs that email ingest is disabled
    assert.equal(updateStartupTracker(tracker, 'Email Ingest: Disabled'), false)
    assert.equal(tracker.emailDisabled, true)

    // 2. The email account line no longer marks email as expected
    assert.equal(updateStartupTracker(tracker, 'Email account: user@example.com'), false)
    assert.equal(tracker.emailExpected, false)

    // 3. Web dashboard announces itself; core becomes ready but web is not yet ready
    assert.equal(updateStartupTracker(tracker, 'Web dashboard enabled on 0.0.0.0:8080'), false)
    assert.equal(tracker.webExpected, true)

    assert.equal(updateStartupTracker(tracker, 'Processes running. Press Ctrl+C to stop gracefully.'), false)
    assert.equal(tracker.coreReady, true)

    // 4. WebServer ready - email is not expected, so startup completes without EmailWatcher
    assert.equal(updateStartupTracker(tracker, 'WebServer: History database connection established'), true)

    // 5. Reverse order: a disabled marker arriving after the account line cancels the expectation
    const lateTracker = {
        coreReady: false,
        webExpected: false,
        webReady: false,
        emailExpected: false,
        emailReady: false,
        emailDisabled: false,
    }
    updateStartupTracker(lateTracker, 'Email account: user@example.com')
    assert.equal(lateTracker.emailExpected, true)
    updateStartupTracker(lateTracker, 'Email Ingest: Disabled')
    assert.equal(lateTracker.emailDisabled, true)
    assert.equal(lateTracker.emailExpected, false)
})

test('buildLogAttemptBlocks gathers retry wait logs and ingestion logs into story attempt blocks rather than system activity blocks', () => {
    const logs = [
        {
            timestamp: '2026-11-04 05:17:32 PM',
            level: 'info',
            message: 'Executing FanFicFare directly: /tmp/tmp1iok1j5n/Save Scumming - RavensDagger_14043.epub',
            attempt_id: 'worker_0-royalroad.com/fiction/127120-1793841452673',
            worker_id: 'worker_0',
            story_url: 'royalroad.com/fiction/127120',
            thread_site: 'royalroad',
        },
        {
            timestamp: '2026-11-04 05:19:09 PM',
            level: 'error',
            message: 'FanFicFare error: Save Scumming - RavensDagger_14043.epub already contains 220 chapters.',
            attempt_id: 'worker_0-royalroad.com/fiction/127120-1793841452673',
            worker_id: 'worker_0',
            story_url: 'royalroad.com/fiction/127120',
            thread_site: 'royalroad',
        },
        {
            timestamp: '2026-11-04 05:19:09 PM',
            level: 'error',
            message: 'Sending Save Scumming - RavensDagger_14043 to waiting queue for retry. Attempt 31, delay 27.1 min',
            attempt_id: 'worker_0-royalroad.com/fiction/127120-1793841452673',
            worker_id: 'worker_0',
            story_url: 'royalroad.com/fiction/127120',
            thread_site: 'royalroad',
        },
        {
            timestamp: '2026-11-04 05:19:09 PM',
            level: 'warning',
            message: 'Waiting ~27.14 minutes for royalroad.com/fiction/127120 in queue royalroad (retry #31)',
        },
        {
            timestamp: '2026-11-04 06:32:08 PM',
            level: 'info',
            message: 'Adding royalroad.com/fiction/164248 to the ingestion queue (Site: royalroad)',
        },
    ]

    const blocks = buildLogAttemptBlocks(logs)

    // No meaningless standalone System Activity blocks for story retries or ingestion
    assert.equal(blocks.some((b) => b.kind === 'system'), false)

    const story127120 = blocks.find((b) => b.url?.includes('127120'))
    assert.ok(story127120)
    assert.equal(story127120.status, 'failed')
    assert.equal(story127120.attemptNumber, 31)
    assert.equal(story127120.lines.length, 4)
    assert.equal(story127120.lines[3].message, 'Waiting ~27.14 minutes for royalroad.com/fiction/127120 in queue royalroad (retry #31)')

    const story164248 = blocks.find((b) => b.url?.includes('164248'))
    assert.ok(story164248)
    assert.equal(story164248.kind, 'story_attempt')
    assert.equal(story164248.site, 'royalroad')
    assert.equal(story164248.lines.length, 1)
})

test('sortLogsChronologically orders newest-first logs top-down (oldest at top, newest at bottom)', () => {
    const burstLogsNewestFirst = [
        { seq: 3, timestamp: '2026-11-05 01:02:03 AM', level: 'info', message: 'Third startup line' },
        { seq: 2, timestamp: '2026-11-05 01:02:03 AM', level: 'info', message: 'Second startup line' },
        { seq: 1, timestamp: '2026-11-05 01:02:03 AM', level: 'info', message: 'First startup line' },
    ]

    const sorted = sortLogsChronologically(burstLogsNewestFirst)
    assert.equal(sorted[0].message, 'First startup line')
    assert.equal(sorted[1].message, 'Second startup line')
    assert.equal(sorted[2].message, 'Third startup line')
})

test('scrubPiiFromLogText auto-redacts email accounts without @ and device names across messages', () => {
    const raw = [
        '2026-11-05 01:02:03 AM [INFO]  Calibre Path: http://192.168.1.50:8195/#Fanfiction',
        '2026-11-05 01:02:03 AM [INFO]  Email Server: imap.gmail.com',
        '2026-11-05 01:02:03 AM [INFO]  Email Account: vavoysh.fanfiction',
        '2026-11-05 01:02:03 AM [INFO]  Pushbullet Notifications: Enabled',
        '2026-11-05 01:02:03 AM [INFO]  Pushbullet Device: Foldly',
        '2026-11-05 01:02:04 AM [DEBUG] Pushbullet device specified: Foldly. Finding device ID...',
        '2026-11-05 01:02:04 AM [DEBUG] Found device ID: u1bX987654321',
        '2026-11-05 01:02:04 AM [DEBUG] Automatically added Pushbullet URL to Apprise: pbul://o.AbCdEfGhIjKlMnOpQrSt1234/u1bX987654321',
        '2026-11-05 01:02:05 AM [DEBUG] Logging in to imap.gmail.com as vavoysh.fanfiction',
        '2026-11-05 01:02:05 AM [DEBUG] Notification delivered to Foldly successfully',
        '2026-11-05 01:02:06 AM [INFO]  Email Account: Not Specified',
        '2026-11-05 01:02:06 AM [INFO]  Pushbullet Device: Not Specified',
        'config = { device = "Foldly", email = "vavoysh.fanfiction" }',
    ].join('\n')

    const res = scrubPiiFromLogText(raw)

    // vavoysh.fanfiction should be redacted everywhere
    assert.equal(res.text.includes('vavoysh.fanfiction'), false)
    assert.equal(res.text.includes('Email Account: [REDACTED_EMAIL]'), true)
    assert.equal(res.text.includes('Logging in to imap.gmail.com as [REDACTED_EMAIL]'), true)
    assert.equal(res.text.includes('email = "[REDACTED_EMAIL]"'), true)

    // Foldly should be redacted everywhere
    assert.equal(res.text.includes('Foldly'), false)
    assert.equal(res.text.includes('Pushbullet Device: [REDACTED_DEVICE]'), true)
    assert.equal(res.text.includes('Pushbullet device specified: [REDACTED_DEVICE]. Finding device ID...'), true)
    assert.equal(res.text.includes('Notification delivered to [REDACTED_DEVICE] successfully'), true)
    assert.equal(res.text.includes('device = "[REDACTED_DEVICE]"'), true)

    // Device ID and Pushbullet token
    assert.equal(res.text.includes('Found device ID: [REDACTED_DEVICE_ID]'), true)
    assert.equal(res.text.includes('pbul://o.[REDACTED_TOKEN]/[REDACTED_DEVICE]'), true)

    // "Not Specified" should NOT be redacted
    assert.equal(res.text.includes('Email Account: Not Specified'), true)
    assert.equal(res.text.includes('Pushbullet Device: Not Specified'), true)
})

test('buildGitHubIssueDraft puts startup logs in top-down chronological order and redacts email account & device name', () => {
    // getStartupLogs returns logs newest-first
    const newestFirstStartupLogs = [
        {
            seq: 6,
            timestamp: '2026-11-05 01:02:03 AM',
            level: 'info',
            message: 'Calibre Path: http://192.168.1.100:8195/#Fanfiction',
        },
        {
            seq: 5,
            timestamp: '2026-11-05 01:02:03 AM',
            level: 'info',
            message: 'Pushbullet Device: Foldly',
        },
        {
            seq: 4,
            timestamp: '2026-11-05 01:02:03 AM',
            level: 'info',
            message: 'Email Account: vavoysh.fanfiction',
        },
        {
            seq: 3,
            timestamp: '2026-11-05 01:02:03 AM',
            level: 'info',
            message: '--- Configuration Details ---',
        },
        {
            seq: 2,
            timestamp: '2026-11-05 01:02:03 AM',
            level: 'info',
            message: 'Using configuration file: /config/config.toml',
        },
        {
            seq: 1,
            timestamp: '2026-11-05 01:02:03 AM',
            level: 'info',
            message: 'For issues and updates, please go to https://github.com/MrTyton/AutomatedFanfic',
        },
    ]

    const draft = buildGitHubIssueDraft({
        block: {
            id: 'block-1',
            kind: 'story_attempt',
            site: 'spacebattles',
            url: 'https://forums.spacebattles.com/threads/123',
            title: 'Light Dragon',
            attemptNumber: 1,
            status: 'success',
            isActive: false,
            startedAt: '2026-11-05 01:02:04 AM',
            endedAt: '2026-11-05 01:02:10 AM',
            lines: [
                {
                    seq: 10,
                    timestamp: '2026-11-05 01:02:04 AM',
                    level: 'info',
                    message: '(spacebattles) Processing Light Dragon',
                },
            ],
        },
        startupLogs: newestFirstStartupLogs,
        scrubPii: true,
    })

    // Assert top-down reading order in startup block (first line at top, last line at bottom)
    const startupIndex = draft.body.indexOf('Startup & Supervisor Initialization Logs')
    assert.ok(startupIndex > 0)
    const startupSnippet = draft.body.slice(startupIndex)

    const forIssuesIdx = startupSnippet.indexOf('For issues and updates')
    const configDetailsIdx = startupSnippet.indexOf('--- Configuration Details ---')
    const emailAccountIdx = startupSnippet.indexOf('Email Account: [REDACTED_EMAIL]')
    const pbDeviceIdx = startupSnippet.indexOf('Pushbullet Device: [REDACTED_DEVICE]')
    const calibrePathIdx = startupSnippet.indexOf('Calibre Path: http://[REDACTED_IP]:8195/#Fanfiction')

    // Top-down verification: earlier lines MUST appear before later lines!
    assert.ok(forIssuesIdx < configDetailsIdx, 'For issues and updates must appear before Configuration Details')
    assert.ok(configDetailsIdx < emailAccountIdx, 'Configuration Details must appear before Email Account')
    assert.ok(emailAccountIdx < pbDeviceIdx, 'Email Account must appear before Pushbullet Device')
    assert.ok(pbDeviceIdx < calibrePathIdx, 'Pushbullet Device must appear before Calibre Path')

    // Redaction verification: raw PII must not appear
    assert.equal(draft.body.includes('vavoysh.fanfiction'), false)
    assert.equal(draft.body.includes('Foldly'), false)
    assert.equal(draft.body.includes('192.168.1.100'), false)
    assert.ok(draft.detectedPiiCount >= 3)
})

test('buildGitHubIssueDraft omits startup logs when includeStartupLogs is false while keeping environment versions', () => {
    const startupLogs = [
        { seq: 1, timestamp: '2026-11-05 01:02:03 AM', level: 'info', message: 'Starting AutomatedFanfic v7.2.0' },
        { seq: 2, timestamp: '2026-11-05 01:02:03 AM', level: 'info', message: 'Python version: 3.15.2 (CPython)' },
        { seq: 3, timestamp: '2026-11-05 01:02:03 AM', level: 'info', message: 'Email Account: vavoysh.fanfiction' },
    ]

    const draft = buildGitHubIssueDraft({
        block: {
            id: 'block-2',
            kind: 'story_attempt',
            site: 'spacebattles',
            url: 'https://forums.spacebattles.com/threads/123',
            title: 'Light Dragon',
            attemptNumber: 1,
            status: 'failed',
            isActive: false,
            startedAt: '2026-11-05 01:02:04 AM',
            endedAt: '2026-11-05 01:02:10 AM',
            lines: [
                { seq: 10, timestamp: '2026-11-05 01:02:04 AM', level: 'error', message: 'Story download error' },
            ],
        },
        startupLogs,
        includeStartupLogs: false,
    })

    // Environment versions are still extracted and included
    assert.ok(draft.body.includes('### Environment & Component Versions'))
    assert.ok(draft.body.includes('- **AutomatedFanfic**: `v7.2.0`'))
    assert.ok(draft.body.includes('- **Python**: `3.15.2 (CPython)`'))

    // But the raw startup log block is omitted to keep the issue body concise and avoid URL truncation
    assert.equal(draft.body.includes('Startup & Supervisor Initialization Logs'), false)
    assert.equal(draft.body.includes('Email Account:'), false)

    // Verify it easily fits within GitHub URL limit without truncation
    const { url, isTruncated } = buildGitHubIssueUrl({
        repo: 'MrTyton/AutomatedFanfic',
        title: draft.title,
        body: draft.body,
    })
    assert.equal(isTruncated, false)
    assert.ok(url.includes('https://github.com/MrTyton/AutomatedFanfic/issues/new'))
})


test('two separate successful email updates for the same story URL produce two distinct cards rather than collapsing', () => {
    const separateUpdateLogs = [
        // Update 1 (Email 1) - succeeds
        {
            seq: 1,
            timestamp: '2026-11-05 08:00:00 AM',
            level: 'info',
            message: 'Adding forums.spacebattles.com/threads/twi-light-dragon-warcraft-wow.1151204 to the ingestion queue (site: spacebattles)',
            task_id: 'task-email-1',
        },
        {
            seq: 2,
            timestamp: '2026-11-05 08:00:01 AM',
            level: 'info',
            message: '(spacebattles) Processing forums.spacebattles.com/threads/twi-light-dragon-warcraft-wow.1151204',
            thread_site: 'spacebattles',
            story_url: 'https://forums.spacebattles.com/threads/twi-light-dragon-warcraft-wow.1151204',
            story_title: 'Light Dragon',
            worker_id: 'worker_0',
            attempt_id: 'task-email-1-att-1',
            task_id: 'task-email-1',
        },
        {
            seq: 3,
            timestamp: '2026-11-05 08:00:10 AM',
            level: 'info',
            message: '(spacebattles) Successfully processed Light Dragon',
            thread_site: 'spacebattles',
            story_url: 'https://forums.spacebattles.com/threads/twi-light-dragon-warcraft-wow.1151204',
            story_title: 'Light Dragon',
            worker_id: 'worker_0',
            attempt_id: 'task-email-1-att-1',
            task_id: 'task-email-1',
        },
        // Update 2 (Email 2) - arrives later and succeeds
        {
            seq: 20,
            timestamp: '2026-11-05 09:30:00 AM',
            level: 'info',
            message: 'Adding forums.spacebattles.com/threads/twi-light-dragon-warcraft-wow.1151204 to the ingestion queue (site: spacebattles)',
            task_id: 'task-email-2',
        },
        {
            seq: 21,
            timestamp: '2026-11-05 09:30:01 AM',
            level: 'info',
            message: '(spacebattles) Processing forums.spacebattles.com/threads/twi-light-dragon-warcraft-wow.1151204',
            thread_site: 'spacebattles',
            story_url: 'https://forums.spacebattles.com/threads/twi-light-dragon-warcraft-wow.1151204',
            story_title: 'Light Dragon',
            worker_id: 'worker_0',
            attempt_id: 'task-email-2-att-1',
            task_id: 'task-email-2',
        },
        {
            seq: 22,
            timestamp: '2026-11-05 09:30:10 AM',
            level: 'info',
            message: '(spacebattles) Successfully processed Light Dragon',
            thread_site: 'spacebattles',
            story_url: 'https://forums.spacebattles.com/threads/twi-light-dragon-warcraft-wow.1151204',
            story_title: 'Light Dragon',
            worker_id: 'worker_0',
            attempt_id: 'task-email-2-att-1',
            task_id: 'task-email-2',
        },
    ]

    const blocks = buildLogAttemptBlocks(separateUpdateLogs)
    const storyBlocks = blocks.filter((b) => b.kind === 'story_attempt')

    // Must NOT be collapsed into 1 card! Each successful email update is its own card
    assert.equal(storyBlocks.length, 2)

    const [card1, card2] = storyBlocks
    assert.equal(card1.attemptNumber, 1)
    assert.equal(card1.status, 'success')
    assert.equal(card2.attemptNumber, 1)
    assert.equal(card2.status, 'success')
})

test('multiple retry attempts with the same task_id are grouped into a single card with attempts', () => {
    const retryLogs = [
        {
            seq: 1,
            timestamp: '2026-11-05 08:00:00 AM',
            level: 'info',
            message: '(fanfiction) Processing https://www.fanfiction.net/s/1111/1/',
            thread_site: 'fanfiction',
            story_url: 'https://www.fanfiction.net/s/1111/1/',
            worker_id: 'worker_0',
            attempt_id: 'task-retry-1-att-1',
            task_id: 'task-retry-1',
        },
        {
            seq: 2,
            timestamp: '2026-11-05 08:00:05 AM',
            level: 'error',
            message: '(fanfiction) Failed to download https://www.fanfiction.net/s/1111/1/: Network error',
            thread_site: 'fanfiction',
            story_url: 'https://www.fanfiction.net/s/1111/1/',
            worker_id: 'worker_0',
            attempt_id: 'task-retry-1-att-1',
            task_id: 'task-retry-1',
        },
        {
            seq: 3,
            timestamp: '2026-11-05 08:00:06 AM',
            level: 'warning',
            message: 'Waiting ~1.00 minutes for https://www.fanfiction.net/s/1111/1/ in queue fanfiction (retry #1)',
            task_id: 'task-retry-1',
        },
        {
            seq: 4,
            timestamp: '2026-11-05 08:01:06 AM',
            level: 'info',
            message: '(fanfiction) Processing https://www.fanfiction.net/s/1111/1/',
            thread_site: 'fanfiction',
            story_url: 'https://www.fanfiction.net/s/1111/1/',
            worker_id: 'worker_1',
            attempt_id: 'task-retry-1-att-2',
            task_id: 'task-retry-1',
        },
        {
            seq: 5,
            timestamp: '2026-11-05 08:01:10 AM',
            level: 'info',
            message: '(fanfiction) Successfully processed Good Fic',
            thread_site: 'fanfiction',
            story_url: 'https://www.fanfiction.net/s/1111/1/',
            story_title: 'Good Fic',
            worker_id: 'worker_1',
            attempt_id: 'task-retry-1-att-2',
            task_id: 'task-retry-1',
        },
    ]

    const blocks = buildLogAttemptBlocks(retryLogs)
    const storyBlocks = blocks.filter((b) => b.kind === 'story_attempt')

    // Same task_id must be grouped into 1 card with 2 attempts
    assert.equal(storyBlocks.length, 1)
    const card = storyBlocks[0]
    assert.ok(card.attempts)
    assert.equal(card.attempts.length, 2)
    assert.equal(card.attempts[0].attemptNumber, 1)
    assert.equal(card.attempts[0].status, 'failed')
    assert.equal(card.attempts[1].attemptNumber, 2)
    assert.equal(card.attempts[1].status, 'success')
})
