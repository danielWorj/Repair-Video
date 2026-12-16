import 'package:flutter/material.dart';

import 'home_page.dart';

void main() {
  runApp(const ReVideoApp());
}

const brand = Color(0xFFEF5A21);

class ReVideoApp extends StatelessWidget {
  const ReVideoApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'ReVideo',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: brand),
        useMaterial3: true,
      ),
      darkTheme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: brand, brightness: Brightness.dark),
        useMaterial3: true,
      ),
      home: const HomePage(),
    );
  }
}
