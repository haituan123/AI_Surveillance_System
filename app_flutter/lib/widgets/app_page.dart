import 'package:flutter/material.dart';

import '../theme/app_tokens.dart';

class AppPage extends StatelessWidget {
  const AppPage({
    super.key,
    required this.children,
    this.maxWidth = AppLayout.pageMaxWidth,
    this.alignment,
    this.fillLastChild = false,
  });

  final List<Widget> children;
  final double maxWidth;
  final AlignmentGeometry? alignment;
  final bool fillLastChild;

  @override
  Widget build(BuildContext context) {
    return LayoutBuilder(
      builder: (context, constraints) {
        final horizontalPadding = constraints.maxWidth >= AppBreakpoints.desktop
            ? AppSpacing.xxl
            : AppSpacing.lg;

        final padding = EdgeInsets.fromLTRB(
          horizontalPadding,
          horizontalPadding,
          horizontalPadding,
          AppSpacing.xxl,
        );
        final content = Align(
          alignment:
              alignment ??
              (constraints.maxWidth >= AppBreakpoints.desktop
                  ? Alignment.topLeft
                  : Alignment.topCenter),
          child: ConstrainedBox(
            constraints: BoxConstraints(maxWidth: maxWidth),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: fillLastChild && children.isNotEmpty
                  ? [
                      ...children.take(children.length - 1),
                      Expanded(child: children.last),
                    ]
                  : children,
            ),
          ),
        );
        return fillLastChild
            ? Padding(padding: padding, child: content)
            : SingleChildScrollView(padding: padding, child: content);
      },
    );
  }
}
