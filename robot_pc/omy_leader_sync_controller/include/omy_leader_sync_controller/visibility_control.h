// Copyright 2017 Open Source Robotics Foundation, Inc.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

#ifndef OMY_LEADER_SYNC_CONTROLLER__VISIBILITY_CONTROL_H_
#define OMY_LEADER_SYNC_CONTROLLER__VISIBILITY_CONTROL_H_

#if defined _WIN32 || defined __CYGWIN__
#ifdef __GNUC__
#define OMY_LEADER_SYNC_CONTROLLER_EXPORT __attribute__((dllexport))
#define OMY_LEADER_SYNC_CONTROLLER_IMPORT __attribute__((dllimport))
#else
#define OMY_LEADER_SYNC_CONTROLLER_EXPORT __declspec(dllexport)
#define OMY_LEADER_SYNC_CONTROLLER_IMPORT __declspec(dllimport)
#endif
#ifdef OMY_LEADER_SYNC_CONTROLLER_BUILDING_DLL
#define OMY_LEADER_SYNC_CONTROLLER_PUBLIC OMY_LEADER_SYNC_CONTROLLER_EXPORT
#else
#define OMY_LEADER_SYNC_CONTROLLER_PUBLIC OMY_LEADER_SYNC_CONTROLLER_IMPORT
#endif
#define OMY_LEADER_SYNC_CONTROLLER_PUBLIC_TYPE OMY_LEADER_SYNC_CONTROLLER_PUBLIC
#define OMY_LEADER_SYNC_CONTROLLER_LOCAL
#else
#define OMY_LEADER_SYNC_CONTROLLER_EXPORT __attribute__((visibility("default")))
#define OMY_LEADER_SYNC_CONTROLLER_IMPORT
#if __GNUC__ >= 4
#define OMY_LEADER_SYNC_CONTROLLER_PUBLIC __attribute__((visibility("default")))
#define OMY_LEADER_SYNC_CONTROLLER_LOCAL __attribute__((visibility("hidden")))
#else
#define OMY_LEADER_SYNC_CONTROLLER_PUBLIC
#define OMY_LEADER_SYNC_CONTROLLER_LOCAL
#endif
#define OMY_LEADER_SYNC_CONTROLLER_PUBLIC_TYPE
#endif

#endif  // OMY_LEADER_SYNC_CONTROLLER__VISIBILITY_CONTROL_H_
