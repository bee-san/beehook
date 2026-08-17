cmake_minimum_required(VERSION 3.20)
project(beehook_audio LANGUAGES CXX)

add_executable(beehook-audio main.cpp)
target_compile_features(beehook-audio PRIVATE cxx_std_17)

if(WIN32)
  target_compile_definitions(beehook-audio PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
  target_link_libraries(beehook-audio PRIVATE ole32 mmdevapi)
endif()

include(CTest)
if(BUILD_TESTING)
  add_executable(beehook-audio-args-test test_args.cpp)
  target_compile_features(beehook-audio-args-test PRIVATE cxx_std_17)
  add_test(NAME beehook-audio-args COMMAND beehook-audio-args-test)
endif()
