import 'package:app_flutter/core/app_settings.dart';
import 'package:app_flutter/screens/logs_screen.dart';
import 'package:app_flutter/services/security_service.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

void main() {
  testWidgets(
    'logs screen combines detections alerts and uploaded video events by time',
    (tester) async {
      final client = MockClient((request) async {
        switch (request.url.path) {
          case '/logs':
            return http.Response(
              '[{"id":1,"session_id":3,"track_id":2,'
              '"status":"known","member_name":"Alice",'
              '"camera_name":"Front door","confidence":0.94,'
              '"detected_at":"2026-11-19T08:00:00Z"}]',
              200,
            );
          case '/alerts':
            return http.Response(
              '[{"id":2,"detection_log_id":1,'
              '"alert_type":"restricted_area",'
              '"message":"Unknown person entered Lobby",'
              '"camera_name":"Lobby camera","is_read":false,'
              '"created_at":"2026-11-19T08:01:00Z",'
              '"snapshot_url":"/alerts/2/snapshot"}]',
              200,
            );
          case '/logs/security-events':
            return http.Response(
              '[{"id":3,"source_id":"qa-fight",'
              '"source_type":"qa_video","source_name":"fight.mp4",'
              '"camera_name":null,"event_type":"fighting",'
              '"start_timestamp":2.5,"end_timestamp":4.0,'
              '"confidence":0.87,"detected_label":"person",'
              '"actor_track_ids":[3,8],"status":"open",'
              '"snapshot_url":"/logs/security-events/3/snapshot",'
              '"created_at":"2026-11-19T08:02:00Z"},'
              '{"id":4,"source_id":"qa-fire","source_type":"qa_video",'
              '"source_name":"fire.mp4","event_type":"fire_smoke",'
              '"start_timestamp":2,"end_timestamp":3,"confidence":0.8,"status":"open",'
              '"created_at":"2026-11-19T07:59:00Z"},'
              '{"id":5,"source_id":"live_session_3","source_type":"camera",'
              '"source_name":"Lobby camera","event_type":"fighting",'
              '"start_timestamp":12,"end_timestamp":14,"confidence":0.8,"status":"open",'
              '"created_at":"2026-11-19T07:58:00Z"}]',
              200,
            );
        }
        return http.Response('Not found', 404);
      });
      final settings = AppSettingsController();
      addTearDown(settings.dispose);
      final service = SecurityService(
        client: client,
        baseUrl: 'http://backend.test',
      );

      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(1200, 900);
      addTearDown(() {
        tester.view.resetDevicePixelRatio();
        tester.view.resetPhysicalSize();
      });

      await tester.pumpWidget(
        AppSettingsScope(
          controller: settings,
          child: MaterialApp(home: LogsScreen(service: service)),
        ),
      );
      await tester.pumpAndSettle();

      final board = find.byKey(const ValueKey('logs-board'));
      expect(tester.getBottomLeft(board).dy, closeTo(900 - 32, 1));
      expect(find.byType(TabBar), findsNothing);
      expect(find.text('DETECTION LOG'), findsOneWidget);
      expect(find.text('ALERT'), findsOneWidget);
      expect(find.text('UPLOADED VIDEO EVENT'), findsWidgets);
      expect(find.textContaining('fight.mp4'), findsOneWidget);
      expect(
        find.byKey(const ValueKey('security-filter-restrictedArea')),
        findsOneWidget,
      );
      expect(find.byKey(const ValueKey('alert-snapshot-2')), findsOneWidget);
      expect(
        find.byKey(const ValueKey('security-event-snapshot-3')),
        findsOneWidget,
      );

      final videoTop = tester
          .getTopLeft(find.byKey(const ValueKey('unified-securityEvent-3')))
          .dy;
      final alertTop = tester.getTopLeft(find.text('ALERT')).dy;
      final detectionTop = tester.getTopLeft(find.text('DETECTION LOG')).dy;
      expect(videoTop, lessThan(alertTop));
      expect(alertTop, lessThan(detectionTop));

      expect(find.text('Delete all logs'), findsNothing);
      final knownFilter = find.byKey(
        const ValueKey('security-filter-knownPerson'),
      );
      final unknownFilter = find.byKey(
        const ValueKey('security-filter-unknownPerson'),
      );
      expect(knownFilter, findsOneWidget);
      expect(unknownFilter, findsOneWidget);
      await tester.tap(knownFilter);
      await tester.pumpAndSettle();
      await tester.tap(unknownFilter);
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('logs-source-uploaded')));
      await tester.pumpAndSettle();
      expect(knownFilter, findsNothing);
      expect(unknownFilter, findsNothing);
      expect(find.text('DETECTION LOG'), findsNothing);
      expect(find.text('ALERT'), findsNothing);
      expect(find.text('LIVE SECURITY EVENT'), findsNothing);
      expect(find.textContaining('fire.mp4'), findsOneWidget);

      await tester.tap(find.byKey(const ValueKey('security-filter-fighting')));
      await tester.pumpAndSettle();
      expect(find.textContaining('fire.mp4'), findsNothing);
      expect(
        find.byKey(const ValueKey('unified-securityEvent-3')),
        findsOneWidget,
      );
      await tester.tap(find.byKey(const ValueKey('logs-video-filter')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('fire.mp4').last);
      await tester.pumpAndSettle();
      expect(find.text('No matching security activity'), findsOneWidget);
      await tester.tap(find.text('All events'));
      await tester.pumpAndSettle();
      expect(
        find.byKey(const ValueKey('unified-securityEvent-4')),
        findsOneWidget,
      );
      expect(
        find.byKey(const ValueKey('unified-securityEvent-3')),
        findsNothing,
      );

      await tester.tap(find.byKey(const ValueKey('logs-source-live')));
      await tester.pumpAndSettle();
      expect(knownFilter, findsOneWidget);
      expect(unknownFilter, findsOneWidget);
      expect(find.text('UPLOADED VIDEO EVENT'), findsNothing);
      expect(find.text('LIVE SECURITY EVENT'), findsOneWidget);
      expect(find.text('Delete all logs'), findsOneWidget);
      expect(tester.getBottomLeft(board).dy, closeTo(900 - 32, 1));

      tester.view.physicalSize = const Size(1200, 1100);
      await tester.pumpAndSettle();
      expect(tester.getBottomLeft(board).dy, closeTo(1100 - 32, 1));

      await tester.pumpWidget(const SizedBox.shrink());
    },
  );

  testWidgets('bulk delete controls remove logs and alerts immediately', (
    tester,
  ) async {
    var hasLogs = true;
    var hasAlerts = true;
    var logDeleteCalls = 0;
    var alertDeleteCalls = 0;
    final client = MockClient((request) async {
      if (request.method == 'DELETE' && request.url.path == '/logs/all') {
        hasLogs = false;
        logDeleteCalls += 1;
        return http.Response('{"deleted_count":1}', 200);
      }
      if (request.method == 'DELETE' && request.url.path == '/alerts/all') {
        hasAlerts = false;
        alertDeleteCalls += 1;
        return http.Response('{"deleted_count":1}', 200);
      }
      switch (request.url.path) {
        case '/logs':
          return http.Response(
            hasLogs
                ? '[{"id":1,"session_id":3,"track_id":2,'
                      '"status":"known","member_name":"Alice",'
                      '"camera_name":"Front door","confidence":0.94,'
                      '"detected_at":"2026-11-19T08:00:00Z"}]'
                : '[]',
            200,
          );
        case '/alerts':
          return http.Response(
            hasAlerts
                ? '[{"id":2,"detection_log_id":1,'
                      '"alert_type":"restricted_area",'
                      '"message":"Person entered restricted area Lobby",'
                      '"camera_name":"Lobby camera","is_read":false,'
                      '"created_at":"2026-11-19T08:01:00Z",'
                      '"snapshot_url":null}]'
                : '[]',
            200,
          );
        case '/logs/security-events':
          return http.Response('[]', 200);
      }
      return http.Response('Not found', 404);
    });
    final settings = AppSettingsController();
    addTearDown(settings.dispose);

    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(1200, 900);
    addTearDown(() {
      tester.view.resetDevicePixelRatio();
      tester.view.resetPhysicalSize();
    });

    await tester.pumpWidget(
      AppSettingsScope(
        controller: settings,
        child: MaterialApp(
          home: LogsScreen(
            service: SecurityService(
              client: client,
              baseUrl: 'http://backend.test',
            ),
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();

    await tester.tap(find.byKey(const ValueKey('logs-source-live')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Delete all logs'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Delete'));
    await tester.pumpAndSettle();

    expect(logDeleteCalls, 1);
    expect(find.text('DETECTION LOG'), findsNothing);

    await tester.tap(find.text('Delete all alerts'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Delete'));
    await tester.pumpAndSettle();

    expect(alertDeleteCalls, 1);
    expect(find.text('ALERT'), findsNothing);

    await tester.pumpWidget(const SizedBox.shrink());
  });
}
