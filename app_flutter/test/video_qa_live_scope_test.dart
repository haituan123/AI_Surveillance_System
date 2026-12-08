import 'dart:async';
import 'dart:convert';

import 'package:app_flutter/core/app_settings.dart';
import 'package:app_flutter/screens/video_qa_screen.dart';
import 'package:app_flutter/services/qa_service.dart';
import 'package:app_flutter/services/security_service.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

void main() {
  testWidgets('All videos stays selected after replies and evidence review', (
    tester,
  ) async {
    final loadDetail = Completer<void>();
    final questions = <Map<String, dynamic>>[];
    const conversation = {'id': 7, 'title': 'Two videos'};
    final qaClient = MockClient((request) async {
      switch (request.url.path) {
        case '/qa/conversations':
          return http.Response(jsonEncode([conversation]), 200);
        case '/qa/conversations/7':
          await loadDetail.future;
          return http.Response(
            jsonEncode({
              'conversation': conversation,
              'uploaded_videos': [
                for (final id in [1, 2])
                  {
                    'id': id,
                    'conversation_id': 7,
                    'video_id': 'clip-$id',
                    'filename': 'Clip $id.mp4',
                    'status': 'completed',
                  },
              ],
            }),
            200,
          );
        case '/qa/ask':
          questions.add(jsonDecode(request.body) as Map<String, dynamic>);
          return http.Response(
            jsonEncode({
              'id': questions.length,
              'conversation_id': 7,
              'user_query_vi': questions.last['question'],
              'response_vi': 'Answer ${questions.length}',
              'evidences': [
                if (questions.length == 1)
                  {
                    'id': 1,
                    'message_id': 1,
                    'start_timestamp': 0,
                    'end_timestamp': 1,
                    'source_video_id': 'live_session_42',
                    'explanation': 'Evidence from the conversation',
                  },
              ],
            }),
            200,
          );
      }
      return http.Response('Not found', 404);
    });
    final settings = AppSettingsController();
    addTearDown(settings.dispose);
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(1440, 1000);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.view.resetPhysicalSize);
    await tester.pumpWidget(
      AppSettingsScope(
        controller: settings,
        child: MaterialApp(
          home: VideoQAScreen(
            qaService: QAService(
              client: qaClient,
              baseUrl: 'http://backend.test',
            ),
            securityService: SecurityService(
              client: MockClient((_) async => http.Response('', 404)),
            ),
          ),
        ),
      ),
    );
    await tester.pump();
    await tester.tap(find.byKey(const ValueKey('collapse-video-rail')));
    await tester.pump();
    loadDetail.complete();
    await tester.pumpAndSettle();

    Future<void> ask(String question) async {
      await tester.enterText(
        find.byKey(const ValueKey('qa-question-input')),
        question,
      );
      await tester.tap(find.byKey(const ValueKey('qa-send-question')));
      await tester.pump(const Duration(milliseconds: 200));
      await tester.pumpAndSettle();
    }

    await ask('What happened in both videos?');
    expect(questions, hasLength(1));
    expect(find.text('Answer 1'), findsOneWidget);
    await tester.ensureVisible(find.text('Evidence from the conversation'));
    await tester.tap(find.text('Evidence from the conversation'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Close'));
    await tester.pumpAndSettle();
    await ask('What happened next?');

    expect(questions, hasLength(2));
    for (final question in questions) {
      expect(question['session_or_video_id'], isNull);
      expect(question['session_or_video_ids'], isNull);
      expect(question['all_conversation_uploads'], true);
    }

    await tester.tap(find.byKey(const ValueKey('qa-scope-category')));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('qa-live-scope-option')), findsOneWidget);
    expect(
      find.byKey(const ValueKey('qa-camera-history-option')),
      findsOneWidget,
    );
    expect(
      find.byKey(const ValueKey('qa-upload-scope-option')),
      findsOneWidget,
    );
    expect(find.text('Saved review notes'), findsNothing);
    await tester.tap(find.byKey(const ValueKey('qa-upload-scope-option')));
    await tester.pumpAndSettle();

    await tester.tap(find.byKey(const ValueKey('qa-scope-detail')));
    await tester.pumpAndSettle();
    expect(
      find.descendant(
        of: find.byType(PopupMenuItem<String>),
        matching: find.text('All videos (2)'),
      ),
      findsOneWidget,
    );
    await tester.tap(find.text('Saved review notes'));
    await tester.pumpAndSettle();
    await ask('What happened in my saved notes?');
    expect(questions.last['surveillance_upload_history'], true);
    expect(questions.last['all_conversation_uploads'], isNull);
    expect(questions.last['session_or_video_id'], isNull);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets('Q&A can target the active livestream session', (tester) async {
    Map<String, dynamic>? askPayload;
    final reply = Completer<void>();
    final qaClient = MockClient((request) async {
      if (request.method == 'GET' && request.url.path == '/qa/conversations') {
        return http.Response('[]', 200);
      }
      if (request.method == 'POST' && request.url.path == '/qa/ask') {
        askPayload = jsonDecode(request.body) as Map<String, dynamic>;
        await reply.future;
        return http.Response(
          jsonEncode({
            'id': 1,
            'conversation_id': 1,
            'user_query_vi': 'Who is in the livestream?',
            'translated_query_en': 'Who is in the livestream?',
            'reasoning_en': '',
            'response_vi': 'One person is visible.',
            'question_type': 'counting',
            'created_at': 'now',
            'evidences': <dynamic>[],
          }),
          200,
        );
      }
      return http.Response('Not found', 404);
    });
    final securityClient = MockClient((request) async {
      switch (request.url.path) {
        case '/cameras':
          return http.Response(
            '[{"id":7,"name":"Lobby camera","source":"0",'
            '"location":"Lobby","is_active":true}]',
            200,
          );
        case '/surveillance/status':
          return http.Response(
            '{"state":"running","running":true,"camera_id":7,'
            '"session_id":42,"frames_processed":30,"fps":12.5,'
            '"started_at":"2026-11-22T10:00:00Z",'
            '"error_message":null}',
            200,
          );
      }
      return http.Response('Not found', 404);
    });
    final settings = AppSettingsController();
    addTearDown(settings.dispose);

    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(900, 800);
    addTearDown(() {
      tester.view.resetDevicePixelRatio();
      tester.view.resetPhysicalSize();
    });

    await tester.pumpWidget(
      AppSettingsScope(
        controller: settings,
        child: MaterialApp(
          home: VideoQAScreen(
            qaService: QAService(
              client: qaClient,
              baseUrl: 'http://backend.test',
            ),
            securityService: SecurityService(
              client: securityClient,
              baseUrl: 'http://backend.test',
            ),
          ),
        ),
      ),
    );
    await tester.pump(const Duration(milliseconds: 200));

    expect(find.text('Lobby camera · Live'), findsWidgets);
    expect(find.byKey(const ValueKey('qa-live-preview')), findsOneWidget);

    await tester.enterText(
      find.byKey(const ValueKey('qa-question-input')),
      'Who is in the livestream?',
    );
    await tester.tap(find.byKey(const ValueKey('qa-send-question')));
    await tester.pump(const Duration(milliseconds: 200));

    expect(askPayload, isNotNull);
    expect(find.text('Who is in the livestream?'), findsOneWidget);
    expect(find.text('Reviewing the video evidence…'), findsOneWidget);
    reply.complete();
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 300));
    expect(find.text('Reviewing the video evidence…'), findsNothing);
    expect(find.text('One person is visible.'), findsOneWidget);
    expect(askPayload!['camera_id'], 7);
    expect(askPayload!['session_or_video_id'], 'live_session_42');
    expect(askPayload!['session_or_video_ids'], isNull);

    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets('stopped livestream remains available and can be started', (
    tester,
  ) async {
    int? startedCameraId;
    final asked = <Map<String, dynamic>>[];
    final qaClient = MockClient((request) async {
      if (request.method == 'GET' && request.url.path == '/qa/conversations') {
        return http.Response('[]', 200);
      }
      if (request.method == 'POST' && request.url.path == '/qa/ask') {
        asked.add(jsonDecode(request.body) as Map<String, dynamic>);
        return http.Response(
          jsonEncode({
            'id': asked.length,
            'conversation_id': 1,
            'user_query_vi': asked.last['question'],
            'response_vi': 'Historical observation',
            'evidences': [],
          }),
          200,
        );
      }
      return http.Response('Not found', 404);
    });
    final securityClient = MockClient((request) async {
      switch (request.url.path) {
        case '/cameras':
          return http.Response(
            '[{"id":7,"name":"Lobby camera","source":"0",'
            '"location":"Lobby","is_active":true}]',
            200,
          );
        case '/surveillance/status':
          return http.Response(
            '{"state":"idle","running":false,"camera_id":null,'
            '"session_id":null,"frames_processed":0,"fps":0,'
            '"started_at":null,"error_message":null}',
            200,
          );
        case '/surveillance/start':
          startedCameraId =
              (jsonDecode(request.body) as Map<String, dynamic>)['camera_id']
                  as int;
          return http.Response(
            '{"state":"running","running":true,"camera_id":7,'
            '"session_id":43,"frames_processed":0,"fps":0,'
            '"started_at":"2026-11-22T10:00:00Z",'
            '"error_message":null}',
            200,
          );
      }
      return http.Response('Not found', 404);
    });
    final settings = AppSettingsController();
    addTearDown(settings.dispose);

    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(900, 800);
    addTearDown(() {
      tester.view.resetDevicePixelRatio();
      tester.view.resetPhysicalSize();
    });

    await tester.pumpWidget(
      AppSettingsScope(
        controller: settings,
        child: MaterialApp(
          home: VideoQAScreen(
            qaService: QAService(
              client: qaClient,
              baseUrl: 'http://backend.test',
            ),
            securityService: SecurityService(
              client: securityClient,
              baseUrl: 'http://backend.test',
            ),
          ),
        ),
      ),
    );
    await tester.pump(const Duration(milliseconds: 200));

    expect(find.textContaining('Livestream is stopped'), findsWidgets);
    expect(find.byKey(const ValueKey('qa-live-stopped-panel')), findsOneWidget);

    await tester.enterText(
      find.byKey(const ValueKey('qa-question-input')),
      'When did the incident happen?',
    );
    await tester.tap(find.byKey(const ValueKey('qa-send-question')));
    await tester.pumpAndSettle();
    expect(asked.single['camera_history'], true);
    expect(asked.single['camera_id'], 7);
    expect(asked.single['session_or_video_id'], isNull);
    expect(startedCameraId, isNull);

    await tester.tap(find.byKey(const ValueKey('qa-start-livestream')));
    await tester.pump(const Duration(milliseconds: 200));

    expect(startedCameraId, 7);
    expect(find.byKey(const ValueKey('qa-live-preview')), findsOneWidget);

    await tester.pumpWidget(const SizedBox.shrink());
  });
}
