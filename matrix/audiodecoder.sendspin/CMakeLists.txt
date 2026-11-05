cmake_minimum_required(VERSION 3.20)
project(audiodecoder.sendspin LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_library(audiodecoder.sendspin SHARED src/audiodecoder.cpp)
set_target_properties(audiodecoder.sendspin PROPERTIES PREFIX "")
target_include_directories(audiodecoder.sendspin PRIVATE src)
