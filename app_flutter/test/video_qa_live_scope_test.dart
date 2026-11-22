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
  testWidgets('Q&A can target the active livestream session', (tester) async {
    Map<String, dynamic>? askPayload;
    final qaClient = MockClient((request) async {
      if (request.method == 'GET' && request.url.path == '/qa/conversations') {
        return http.Response('[]', 200);
      }
      if (request.method == 'POST' && request.url.path == '/qa/ask') {
        askPayload = jsonDecode(request.body) as Map<String, dynamic>;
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

    expect(
      find.textContaining('Ask about livestream: Lobby camera'),
      findsWidgets,
    );
    expect(find.byKey(const ValueKey('qa-live-preview')), findsOneWidget);

    await tester.enterText(
      find.byKey(const ValueKey('qa-question-input')),
      'Who is in the livestream?',
    );
    await tester.tap(find.byKey(const ValueKey('qa-send-question')));
    await tester.pump(const Duration(milliseconds: 200));

    expect(askPayload, isNotNull);
    expect(askPayload!['camera_id'], 7);
    expect(askPayload!['session_or_video_id'], 'live_session_42');
    expect(askPayload!['session_or_video_ids'], isNull);

    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets('stopped livestream remains available and can be started', (
    tester,
  ) async {
    int? startedCameraId;
    final qaClient = MockClient((request) async {
      if (request.method == 'GET' && request.url.path == '/qa/conversations') {
        return http.Response('[]', 200);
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

    await tester.tap(find.byKey(const ValueKey('qa-start-livestream')));
    await tester.pump(const Duration(milliseconds: 200));

    expect(startedCameraId, 7);
    expect(find.byKey(const ValueKey('qa-live-preview')), findsOneWidget);

    await tester.pumpWidget(const SizedBox.shrink());
  });
}
