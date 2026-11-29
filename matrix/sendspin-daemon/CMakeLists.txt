cmake_minimum_required(VERSION 3.20)
project(sendspin-daemon LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# sendspin-cpp zdrojaky (sourorozenec v kodi_repo, montovany do kontejneru)
set(SENDSPIN_CPP_DIR "" CACHE PATH "Path to sendspin-cpp checkout")
if(NOT SENDSPIN_CPP_DIR)
  message(FATAL_ERROR "Pass -DSENDSPIN_CPP_DIR=/path/to/sendspin-cpp")
endif()

# vypni exampley/testy knihovny
set(BUILD_EXAMPLES OFF)
set(SENDSPIN_BUILD_TESTS OFF)
set(SENDSPIN_ENABLE_SOURCE OFF)
set(SENDSPIN_ENABLE_COLOR OFF)

add_subdirectory(${SENDSPIN_CPP_DIR} ${CMAKE_BINARY_DIR}/sendspin-cpp)

# ALSA cross hinty (multiarch sysroot v kontejneru, nativne prazdne = standardni cesty)
set(ALSA_SYSROOT "" CACHE PATH "Cross sysroot with alsa headers/lib (e.g. /usr/aarch64-linux-gnu)")
find_path(ALSA_INCLUDE_DIR alsa/asoundlib.h
  HINTS ${ALSA_SYSROOT}/include /usr/include)
find_library(ALSA_LIBRARY asound
  HINTS ${ALSA_SYSROOT}/lib /usr/lib /usr/lib/x86_64-linux-gnu)

find_package(Threads REQUIRED)

add_executable(sendspin-daemon
  src/main.cpp
  src/alsa_sink.cpp
  src/ring_writer.cpp
  src/config.cpp
  src/kodi_glue.cpp
  src/file_persistence_provider.cpp
)

target_include_directories(sendspin-daemon PRIVATE src ${ALSA_INCLUDE_DIR})
target_link_libraries(sendspin-daemon PRIVATE sendspin ${ALSA_LIBRARY} Threads::Threads)
